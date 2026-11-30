'''	Access to DICOM headers held in pydicom datasets or in dictionaries of tags (the simplified
	tags of an Orthanc instance, the main DICOM tags of a series), so that the same reader serves
	retrieved files and the tags index of the imaging server.

	The helpers sit below the remote model layer (they import only the API settings) and are shared
	by the Orthanc models and the imaging helpers.

	@fn dcm_header_value: read a header, empty values as the default
	@fn dcm_header_uid: read a UID header as a stripped string
	@fn dcm_referenced_series_uids: Series Instance UIDs of the Referenced Series Sequence, in order

	The writers of the Referenced Series Sequence are in `dcmref`.
'''
from client.utils.general import unique_ordered_sequence

from ...apisettings import DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_SR_REF_SERIES_SEQ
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
