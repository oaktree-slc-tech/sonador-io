'''	Comparison of generated DICOM fixtures with the files committed to the repository. A fixture generator
	is reproducible except for the version of highdicom that wrote the document, which highdicom records in
	the Implementation Version Name of the file meta information and in the Software Versions of its
	Contributing Equipment item. The comparison gives the generated document the two values of the committed
	file and then requires the committed bytes, so that a committed fixture stays valid when the installed
	highdicom changes and every other byte of it is still checked. The committed file is never rewritten.
'''
import io

import pydicom

HIGHDICOM_MODEL_NAME = 'highdicom'


def _highdicom_versions(ds):
	'''	The highdicom version values a document records.

		@input ds (pydicom.dataset.FileDataset): the document
		@returns (str or None, list of str): the Implementation Version Name, and the Software Versions of the
			Contributing Equipment items whose model is highdicom, in order
	'''
	items = [item for item in ds.get('ContributingEquipmentSequence', [])
		if str(item.get('ManufacturerModelName', '')) == HIGHDICOM_MODEL_NAME and 'SoftwareVersions' in item]
	return ds.file_meta.get('ImplementationVersionName'), [item.SoftwareVersions for item in items]


def _serialized(ds):
	buf = io.BytesIO()
	ds.save_as(buf, enforce_file_format=True)
	return buf.getvalue()


def dcm_with_versions_of(generated, committed):
	'''	Bytes of a generated DICOM file with the highdicom version values of the committed file in place of
		its own: the Implementation Version Name and the Software Versions of the highdicom Contributing
		Equipment items. Every other element of the generated file is written as generated, and the committed
		file is only read.

		@input generated (bytes): a DICOM Part 10 file just generated
		@input committed (bytes): the DICOM Part 10 file in the repository

		@returns bytes, or None when the generated file is not reproduced by reading and writing it back, or
			the two files do not record the version in the same elements
		@raises pydicom.errors.InvalidDicomError for content that is not a DICOM file
	'''
	ds = pydicom.dcmread(io.BytesIO(generated))
	if _serialized(ds) != generated:
		return None

	version_name, software_versions = _highdicom_versions(pydicom.dcmread(io.BytesIO(committed)))
	own_name, own_versions = _highdicom_versions(ds)
	if (version_name is None) != (own_name is None) or len(software_versions) != len(own_versions):
		return None

	if version_name is not None:
		ds.file_meta.ImplementationVersionName = version_name
	items = [item for item in ds.get('ContributingEquipmentSequence', [])
		if str(item.get('ManufacturerModelName', '')) == HIGHDICOM_MODEL_NAME and 'SoftwareVersions' in item]
	for item, value in zip(items, software_versions):
		item.SoftwareVersions = value

	return _serialized(ds)


def dcm_fixture_bytes_match(generated, committed):
	'''	Whether the bytes of a generated fixture reproduce the committed bytes: identical, or identical once
		the generated document carries the highdicom version values of the committed one
		(`dcm_with_versions_of`). The committed bytes are compared as they are stored, so a difference
		anywhere else in the file, the file meta information included, fails. Content that is not a DICOM
		file is compared as it is.

		@input generated (bytes): content just generated
		@input committed (bytes): content of the file in the repository
		@returns bool
	'''
	if generated == committed:
		return True
	try:
		return dcm_with_versions_of(generated, committed) == committed
	except pydicom.errors.InvalidDicomError:
		return False


def dcm_fixture_files_match(generated, committed):
	'''	Whether a generated fixture file reproduces the committed one (`dcm_fixture_bytes_match`).

		@input generated (str): path of the file just generated
		@input committed (str): path of the file in the repository
		@returns bool
	'''
	with open(generated, 'rb') as a, open(committed, 'rb') as b:
		return dcm_fixture_bytes_match(a.read(), b.read())
