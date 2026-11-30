'''	Coded concepts and content item names: the attributes of a coded concept, the code value helpers that
	read a value from whichever of `CodeValue`, `LongCodeValue` and `URNCodeValue` carries it, and the checks
	of the concept name and the relationship of a DICOM-SR content item. The helpers read pydicom datasets
	and dictionaries of simplified tags alike and import only the constants and the header reader, so the
	data classes and the encoders can both use them.

	@fn dcm_code_value_attribute: attribute a code value is written to
	@fn dcm_code_value: code value of a coded concept
	@fn dcm_code_matches: whether a coded concept is the expected code
	@fn srcontent_name: concept name of a content item
	@fn srcontent_is_named: whether a content item carries a concept name
	@fn srcontent_is_by_reference: whether a content item is a by-reference relationship
	@fn srcontent_holds_by_reference: whether a content item or its subtree holds one
'''
import re

from pydicom import Dataset as DcmDataset

from .constants import DCMHEADER_CODE_VALUE, DCMHEADER_CODING_SCHEME_DESIGNATOR, DCMHEADER_CODING_SCHEME_VERSION, \
	DCMHEADER_CODE_MEANING, DCMHEADER_LONG_CODE_VALUE, DCMHEADER_URN_CODE_VALUE, DCMHEADER_CONCEPT_CODE_SEQUENCE, \
	DCMHEADER_SR_VALUE_TYPE
from .headers import dcm_header_value


DCM_CODED_CONCEPT_HEADERS = (DCMHEADER_CODE_VALUE, DCMHEADER_CODING_SCHEME_DESIGNATOR,
	DCMHEADER_CODE_MEANING, DCMHEADER_CODING_SCHEME_VERSION)
DCM_CODED_CONCEPT_MAPPING = {
	'value': DCMHEADER_CODE_VALUE,
	'scheme_designator': DCMHEADER_CODING_SCHEME_DESIGNATOR,
	'meaning': DCMHEADER_CODE_MEANING,
	'scheme_version': DCMHEADER_CODING_SCHEME_VERSION,
}

# Code value attributes (PS3.3 Table 8.8-1a). Writers select one by convention, readers accept any:
# `URNCodeValue` for a URN or URL, `CodeValue` up to 16 characters, `LongCodeValue` beyond. Values and
# meanings are written verbatim at any length; the DICOM VR limits are followed by convention, not
# enforced (an overlength value or meaning is an `info` diagnostic on read).
DCM_CODE_VALUE_ATTRIBUTES = (DCMHEADER_CODE_VALUE, DCMHEADER_LONG_CODE_VALUE, DCMHEADER_URN_CODE_VALUE)
DCM_CODE_VALUE_MAX_LENGTH = 16
DCM_CODE_MEANING_MAX_LENGTH = 64
DCM_URN_CODE_VALUE_RE = re.compile(r'^(urn:|[a-z][a-z0-9+.\-]*://)', re.IGNORECASE)

# Value types whose Concept Name Code Sequence is optional (PS3.3 C.17.3, Type 1C)
DCMSR_VALUE_TYPES_OPTIONAL_NAME = frozenset(('IMAGE', 'COMPOSITE', 'SCOORD', 'SCOORD3D', 'TCOORD', 'WAVEFORM'))
DCMHEADER_SR_REFERENCED_CONTENT_ITEM_IDENTIFIER = 'ReferencedContentItemIdentifier'


def dcm_code_value_attribute(value):
	'''	Attribute a code value is written to by convention: `URNCodeValue` for a URN or URL,
		`CodeValue` up to 16 characters, `LongCodeValue` beyond.

		@input value (str): the code value; None counts as empty
		@returns str: the attribute keyword
	'''
	text = '' if value is None else str(value)
	if DCM_URN_CODE_VALUE_RE.match(text):
		return DCMHEADER_URN_CODE_VALUE
	return DCMHEADER_LONG_CODE_VALUE if len(text) > DCM_CODE_VALUE_MAX_LENGTH else DCMHEADER_CODE_VALUE


def dcm_code_value(code):
	'''	Code value of a coded concept dataset (or simplified-tags dictionary), from whichever of the
		three value attributes carries it.

		@returns str, or None when none of the attributes is present
	'''
	for attr in DCM_CODE_VALUE_ATTRIBUTES:
		value = dcm_header_value(code, attr)
		if value is not None:
			return str(value)
	return None


def dcm_code_matches(code, expected):
	'''	Whether a coded concept dataset carries the value and scheme designator of `expected`,
		whatever the scheme version and the value attribute used.

		@input code (pydicom.Dataset or dict): the coded concept checked
		@input expected (Code, CodedConcept, pydicom.Dataset or dict): the concept matched; without a
			scheme designator only the value is compared

		@returns bool: False when either is None
	'''
	if code is None or expected is None:
		return False
	expected_value = getattr(expected, 'value', None) if not isinstance(expected, (dict, DcmDataset)) else dcm_code_value(expected)
	expected_scheme = getattr(expected, 'scheme_designator', None) if not isinstance(expected, (dict, DcmDataset)) \
		else dcm_header_value(expected, DCMHEADER_CODING_SCHEME_DESIGNATOR)
	return dcm_code_value(code) == (None if expected_value is None else str(expected_value)) \
		and (expected_scheme is None or dcm_header_value(code, DCMHEADER_CODING_SCHEME_DESIGNATOR) == expected_scheme)


def srcontent_name(item):
	'''	Concept name of a content item: the first item of its Concept Name Code Sequence.

		@returns pydicom.Dataset, or None for an item without a concept name
	'''
	names = dcm_header_value(item, DCMHEADER_CONCEPT_CODE_SEQUENCE)
	return names[0] if names else None


def srcontent_is_named(item, code):
	'''	Whether a content item's concept name matches `code` by value and scheme designator.

		@returns bool
	'''
	return dcm_code_matches(srcontent_name(item), code)


def srcontent_is_by_reference(item):
	'''	Whether a content item is a by-reference relationship: it carries a Referenced Content Item
		Identifier instead of a value. Such items are preserved by the reader and refused by the
		writers, since rewriting the content tree would invalidate their target.

		@returns bool
	'''
	return dcm_header_value(item, DCMHEADER_SR_REFERENCED_CONTENT_ITEM_IDENTIFIER) is not None


def srcontent_holds_by_reference(item):
	'''	Whether a content item is a by-reference relationship or holds one anywhere in its subtree
		(a preserved unknown CONTAINER may carry one). Used wherever a preserved item decides whether
		the document can be rewritten.

		@returns bool
	'''
	if srcontent_is_by_reference(item):
		return True
	return any(srcontent_holds_by_reference(child) for child in (dcm_header_value(item, 'ContentSequence') or []))
