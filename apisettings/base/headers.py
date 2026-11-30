'''	Readers of DICOM headers held in pydicom datasets or in dictionaries of tags (the simplified tags of an
	Orthanc instance, the main DICOM tags of a series), so that the same reader serves retrieved files and
	the tags index of the imaging server. They depend on nothing else in the library.

	@fn dcm_header_value: read a header, empty values as the default
	@fn dcm_header_uid: read a UID header as a stripped string
'''


def dcm_header_value(headers, name, default=None):
	'''	Retrieve a header value from a pydicom dataset or from a dictionary of tags. Both support
		`get(keyword, default)`; objects that do not are read by attribute. Absent headers, None,
		empty and whitespace-only strings are returned as the default; other values (including
		falsey values such as 0 or an empty sequence) are returned as they are.

		@input headers (pydicom.dataset.Dataset or Mapping): headers
		@input name (str): DICOM keyword of the header
		@input default: value returned when the header is absent or empty

		@returns header value or default
	'''
	if headers is None:
		return default

	getter = getattr(headers, 'get', None)
	value = getter(name, None) if callable(getter) else getattr(headers, name, None)
	if value is None or (isinstance(value, str) and not value.strip()):
		return default

	return value


def dcm_header_uid(headers, name):
	'''	Retrieve a UID header as a stripped string, or None if absent or empty. The value is
		normalized (str, surrounding whitespace removed), not validated as a UID.
	'''
	value = dcm_header_value(headers, name)
	return str(value).strip() or None if value is not None else None
