'''	Access to DICOM headers held in pydicom datasets or in dictionaries of tags (the simplified
	tags of an Orthanc instance, the main DICOM tags of a series), so that the same reader serves
	retrieved files and the tags index of the imaging server.

	The helpers sit below the remote model layer (they import only the API settings) and are shared
	by the Orthanc models and the imaging helpers.

	@fn dcm_header_value: read a header, empty values as the default
	@fn dcm_header_uid: read a UID header as a stripped string
	@fn dcm_referenced_series_uids: Series Instance UIDs of the Referenced Series Sequence, in order
	@fn dcm_source_references: items of the Source Instance Sequence, in order

	The writers of the Referenced Series Sequence and of the Source Instance Sequence are in `dcmref`.
'''
from collections import namedtuple

from client.utils.general import unique_ordered_sequence

from ...apisettings import DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_SR_REF_SERIES_SEQ, DCMHEADER_STUDY_INSTANCE_UID, \
	DCMHEADER_SOURCE_INSTANCE_SEQUENCE, DCMHEADER_SR_SOP_CLASS_UID, DCMHEADER_SR_REF_INSTANCE_UID, \
	DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE
from ...apisettings.base.headers import dcm_header_value, dcm_header_uid


def dcm_referenced_series_uids(headers):
	'''	Series Instance UIDs of the series referenced by the headers (Referenced Series Sequence),
		in the order of the sequence, without repeats; items without a UID are skipped.

		@input headers (pydicom.dataset.Dataset or Mapping): headers of the instance
		@returns list of str
	'''
	uids = (dcm_header_uid(item, DCMHEADER_SERIES_INSTANCE_UID)
		for item in dcm_header_value(headers, DCMHEADER_SR_REF_SERIES_SEQ) or [])

	return list(unique_ordered_sequence(uid for uid in uids if uid))


class DcmSourceReference(namedtuple('DcmSourceReference',
		('form', 'series_uid', 'study_uid', 'sop_class_uid', 'sop_instance_uid'))):
	'''	Item of a Source Instance Sequence: a source a derived object (an encapsulated model or
		document) was made from.

		- form (str or None): DCM_SOURCE_FORM_INSTANCE when the item names a SOP instance,
			DCM_SOURCE_FORM_SERIES when it names a series only, None when it names neither. An item
			that names both is an instance item: the instance identifies the source.
		- series_uid, study_uid, sop_class_uid, sop_instance_uid (str or None): identifiers of the item
	'''
	__slots__ = ()


def dcm_source_references(headers):
	'''	Items of the Source Instance Sequence of the headers, in the order of the sequence.

		@input headers (pydicom.dataset.Dataset or Mapping): headers of the instance
		@returns list of DcmSourceReference (empty when the headers carry no sequence)
	'''
	references = []
	for item in dcm_header_value(headers, DCMHEADER_SOURCE_INSTANCE_SEQUENCE) or []:
		series_uid = dcm_header_uid(item, DCMHEADER_SERIES_INSTANCE_UID) or None
		sop_instance_uid = dcm_header_uid(item, DCMHEADER_SR_REF_INSTANCE_UID) or None
		form = DCM_SOURCE_FORM_INSTANCE if sop_instance_uid else DCM_SOURCE_FORM_SERIES if series_uid else None
		references.append(DcmSourceReference(form, series_uid,
			dcm_header_uid(item, DCMHEADER_STUDY_INSTANCE_UID) or None,
			dcm_header_uid(item, DCMHEADER_SR_SOP_CLASS_UID) or None, sop_instance_uid))

	return references
