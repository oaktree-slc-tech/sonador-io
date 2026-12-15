'''	Helper methods for the encoding of 3D STL files to DICOM
'''
import os, logging, posixpath, requests, datetime, itertools, copy, array
from collections import OrderedDict
from collections.abc import Mapping

from io import BytesIO

# Client utilities
from client.utils.urls import validate_url
from client.utils.conversion import str2bool
from client.utils.object import pick
from client.errors import ClientOperationError

# PyDICOM 
import pydicom
from pydicom.sr.codedict import codes as dcmcodes
from pydicom.uid import generate_uid
from pydicom.dataset import Dataset, FileDataset
from pydicom.sequence import Sequence

# HighDICOM
from highdicom.color import CIELabColor

from ..apisettings import DicomMetaKey, DicomMeta, DCM_DATE_STRFORMAT, DCM_TIME_STRFORMAT, \
	IMAGING_SERVER_RESOURCE_SERIES, DCMHEADER_SERIES_NUMBER, DCMHEADER_SERIES_DESCRIPTION, \
	DCMHEADER_SERIES_DATE, DCMHEADER_SERIES_TIME, DCMHEADER_SR_REF_SERIES_SEQ, DCMHEADER_MODALITY, \
	DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_INSTANCE_NUMBER, DCMHEADER_CONTENT_DESCRIPTION, \
	DCMHEADER_CONTENT_DATE, DCMHEADER_CONTENT_TIME, DCMHEADER_RECOMMENDED_DISPLAY_COLOR_VALUE, \
	DCMHEADER_SR_SOP_CLASS_UID, DCMHEADER_SOURCE_INSTANCE_SEQUENCE, DCMHEADER_STUDY_INSTANCE_UID, \
	DCMHEADER_OTHER_STUDIES_REF_SEQ, DCM_SOURCE_FORMS
from ..apisettings.m3d import M3D_DCM_PATIENT_TAGS, M3D_DCM_STUDY_TAGS, M3D_DCM_SERIES_TAGS, \
	M3D_CLINICAL_TRIAL_TAGS, M3D_UNIT_DEFAULT

from ..helpers import srcode2dataset, dcm_encode_series_ref
from ..helpers.color import hex2rgb, rgb2cielab
from ..imaging.helpers.dcmref import dcm_encode_common_instance_reference, dcm_encode_source_instance_seq, \
	dcm_reference_series_list, dcm_reference_study_uid, dcm_reference_instances, dcm_reference_series_uid, \
	dcm_encode_instance_reference

from .media import dcm_encode_stl

logger = logging.getLogger(__name__)


def dcm_encode_m3d_models(sx, m3d_models, m3d_series_uid=None, m3d_series_number=200,
		ref_sopclass_uid=None, m3d_series_headers=None, m3d_instance_headers=None,
		stl_headers=[v for v in itertools.chain(
			M3D_DCM_PATIENT_TAGS, M3D_DCM_STUDY_TAGS, M3D_DCM_SERIES_TAGS, M3D_CLINICAL_TRIAL_TAGS)],
		stl_instance_numbers=None, stl_file_colors=None, stl_units=M3D_UNIT_DEFAULT, privateheaders_blocks=None,
		privateheaders_callback=None, presave_callback=None, dry_run=False, hcache=None,
		source_series=None, source_form=None):
	''' Encode M3D models for the provided imaging series. All provided models will be part of a common series.

		The models are placed in the frame of reference of the source series: the Frame of Reference
		UID and Position Reference Indicator are copied from the source instances (M3D_DCM_SERIES_TAGS,
		see `stl_headers`), the source series is referenced (ReferencedSeriesSequence), and the units
		of the model coordinates are recorded (Measurement Units Code Sequence, `stl_units`).

		A model derived from other series than `sx`, or from several series, names them through
		`source_series`. Each source of the model's own study is an item of the Referenced Series
		Sequence; a source of another study is recorded under the Studies Containing Other Referenced
		Instances Sequence (0008,1200), grouped by study, as the Common Instance Reference module
		requires. `source_form` adds a Source Instance Sequence with one item per source, which the
		Sonador Viewer reads as the evidence of the lineage of the model. The study of a model is the
		one it is written with, after the series and instance headers are applied. Without the two
		arguments the models are encoded as before: one Referenced Series Sequence item for `sx`, and
		no Source Instance Sequence of the encoder's own. Headers pass through unchanged on that path,
		so a Source Instance Sequence or a sequence of other studies given in `m3d_series_headers` or
		`m3d_instance_headers` is written as given.

		@input sx (sonador.imaging.orthanc.base.ImagingSeries): imaging series to be used
			as the source for the M3D models. The models will be linked to the series
			and be part of the same study. The series must hold one slice or more: the headers of
			its first slice are copied to the models, and a series without slices raises IndexError.
		@input m3d_models (dict of file-like object): STL files to be encoded and uploaded to Orthanc
		@input m3d_series_uid (str, default=new UID): UID to be used to identify the M3D model series
		@input m3d_series_number (int, default=200): number to be used for the M3D series
		@input ref_sopclass_uid (str, default=source series class UID): SOP class UID used to 
			identify the source files for the models
		@input stl_headers (iterable): iterable of headers to be sourced from the provided 
			series and copied to the M3D series.
		@input stl_instance_numbers (dict): instance numbers keyed to the file labels
		@input stl_file_colors (dict): color codes keyed to the file labels
		@input stl_units (str, default=M3D_UNIT_DEFAULT): units of distance of the STL coordinates
			(UCUM code of CID 7063), recorded in the Measurement Units Code Sequence of every model
			unless its instance headers provide the sequence
		@input dry_run (bool, default=False): when True, models are converted to encapsulated STL
			but no files are transferred to the server.
		
		@input privateheaders_callback (callable, default=None): Callback function which
			can be used to dynamically add extra headers to the DICOM headers block.
			- visblk (pydicom.dataset.Dataset): Private data block containing
				the private headers.
			- mlabel (str): label of the model
			- dcmfile (pydicom.dataset.Dataset): PyDicom dataset object,
				containing a dictionary of the DICOM data elements.
		
		@input presave_callback (callable, default=None): Callback function invoked before saving
			the modified DICOM file structure. Signature:
			- mlabel (str): label of the model
			- dcmfile (pydicom.dataset.Dataset): PyDicom dataset object,
				containing a dictionary of the DICOM data elements.

		@input source_series (default=None): series the geometry of the models was derived from, when
			they are not `sx` alone. Either an iterable of series, the sources of every model, or a dict
			of iterables keyed to the file labels (a label without an entry has `sx` as its source). Any
			iterable is accepted, a generator included: the sources are read once, before the first
			model is encoded. A series is a series resource with its instances (ImagingSeries, or an SR,
			SEG or encapsulated-document series); a source without instances is refused. Each model
			references every one of its sources, in the order given, and no other series. `sx` remains
			the source of the copied headers.
		@input source_form (str, default=None): form of the Source Instance Sequence items written to
			every model, one per source: DCM_SOURCE_FORM_SERIES (the Series Instance UID of the source,
			a Sonador convention) or DCM_SOURCE_FORM_INSTANCE (the first instance of the source as a
			representative reference, in the item shape of the standard). See
			`sonador.imaging.helpers.dcmref`. None writes no sequence, and removes one that the series
			headers carry when `source_series` is given.

		Instance headers that provide the Referenced Series Sequence, the Studies Containing Other
		Referenced Instances Sequence or the Source Instance Sequence replace the one written here.

		@raises ValueError before any model is encoded or uploaded, for an unknown `source_form`, a model
			without a source series, a source series without a Series Instance UID or without instances,
			or a source instance without a SOP Class UID or SOP Instance UID. The check covers the sources every model will use, the
			linked series included where a model falls back to it. Other errors (a header value pydicom refuses, a failed
			upload) can still surface after earlier models were uploaded.

		@returns hcache (OrderedDict): dictionary of meta keys and metadata for the uploaded data
	'''
	hcache = hcache if isinstance(hcache, (OrderedDict, dict)) else OrderedDict()
	stl_instance_numbers = stl_instance_numbers or {}
	stl_file_colors = stl_file_colors or {}

	# Retrieve white listed set of patient study and series headers. Used by all instances in the series.
	sx_hdata = pick(sx.slices_collection[0].tags, stl_headers)

	# Add series identifiers and extra headers
	m3d_series_uid = m3d_series_uid or generate_uid()
	sx_hdata[DCMHEADER_SERIES_INSTANCE_UID] = m3d_series_uid
	sx_hdata[DCMHEADER_SERIES_NUMBER] = m3d_series_number
	sx_hdata.update(m3d_series_headers or {})

	# Create series timestamp
	sx_ts = datetime.datetime.now()
	sx_hdata[DCMHEADER_SERIES_DATE] = sx_ts.strftime(DCM_DATE_STRFORMAT)
	sx_hdata[DCMHEADER_SERIES_TIME] = sx_ts.strftime(DCM_TIME_STRFORMAT)

	# Reference SOP class UID for the series
	sx_hdata[DCMHEADER_SR_SOP_CLASS_UID] = ref_sopclass_uid or sx.slices_collection[0].sop_class_uid

	# Sources of the models. They are read once, before the first model is encoded: the input may be a
	# generator, and an invalid source must not surface after a model was uploaded.
	def read_sources(sources, mlabel=None):
		if isinstance(sources, (str, DicomMetaKey)) or hasattr(sources, 'series_uid'):
			sources = [sources]
		sources = dcm_reference_series_list(None, list(sources))
		if not sources:
			raise ValueError('%s no source series: provide one or more series, or no entry to use the linked series'
				% ('Model "%s" has' % mlabel if mlabel is not None else 'The models have'))
		return sources

	def check_source(ref):
		'''	A source must supply what its reference items need: a Series Instance UID, and its
			instances, each with a SOP Class and SOP Instance UID. A resource is checked once; two
			resources are checked separately even when they carry the same Series Instance UID, since
			each is read for its own instances.
		'''
		if id(ref) in checked_sources:
			return
		series_uid = dcm_reference_series_uid(ref)
		instances = dcm_reference_instances(ref)
		if not instances:
			raise ValueError('Unable to reference source series %s: the series has no instances' % series_uid)
		for instance in instances:
			dcm_encode_instance_reference(instance)
		checked_sources[id(ref)] = ref

	checked_sources = {}

	if source_form is not None and source_form not in DCM_SOURCE_FORMS:
		raise ValueError('Invalid form of a source reference: %r. Supported forms: %s' % (source_form, ', '.join(DCM_SOURCE_FORMS)))

	shared_sources, label_sources = None, {}
	if isinstance(source_series, Mapping):
		label_sources = dict((mlabel, read_sources(sources, mlabel))
			for mlabel, sources in source_series.items() if sources is not None)
	elif source_series is not None:
		shared_sources = read_sources(source_series)

	# Without the two source arguments the models are encoded as they were before the arguments existed
	legacy_references = source_series is None and source_form is None

	# The sources each model will use, the linked series included where a model falls back to it. All of
	# them are checked before the first model is encoded. A linked series which no model uses as a source
	# supplies the headers only and is not checked.
	model_sources = {}
	if not legacy_references:
		for mlabel in m3d_models:
			model_sources[mlabel] = label_sources.get(mlabel) or shared_sources or [sx]
			for ref in model_sources[mlabel]:
				check_source(ref)

	for i, (mlabel, model_stream) in enumerate(m3d_models.items()):

		# Create copy of series headers and add instance specific elements
		model_hdata = copy.copy(sx_hdata)
		if legacy_references:
			model_hdata[DCMHEADER_SR_REF_SERIES_SEQ] = Sequence([dcm_encode_series_ref(sx)])

		# Instance identifiers and headers (unique to the model)
		model_hdata[DCMHEADER_INSTANCE_NUMBER] = stl_instance_numbers.get(mlabel) or i+1
		instance_headers = (m3d_instance_headers or {}).get(mlabel, {})
		model_hdata.update(instance_headers)

		# References and lineage of the model: the sources its geometry was derived from, arranged by
		# the study the model is written with (the instance headers may set it). Sources of that study
		# are items of the Referenced Series Sequence, sources of other studies are grouped by study.
		if not legacy_references:
			sources = model_sources[mlabel]
			study_uid = model_hdata.get(DCMHEADER_STUDY_INSTANCE_UID) or dcm_reference_study_uid(sx)
			local_refs, other_refs = dcm_encode_common_instance_reference(sources, study_uid=study_uid)

			# A group without a source is not written, and a sequence inherited from the series headers
			# is removed, so that the model names its own sources and no other
			for name, refs in ((DCMHEADER_SR_REF_SERIES_SEQ, local_refs), (DCMHEADER_OTHER_STUDIES_REF_SEQ, other_refs)):
				if name in instance_headers:
					continue
				if refs is not None and len(refs):
					model_hdata[name] = refs
				else:
					model_hdata.pop(name, None)
			# The same holds for the Source Instance Sequence: without a form none is written, and one
			# inherited from the series headers would name the sources of another model
			if DCMHEADER_SOURCE_INSTANCE_SEQUENCE not in instance_headers:
				if source_form:
					model_hdata[DCMHEADER_SOURCE_INSTANCE_SEQUENCE] = dcm_encode_source_instance_seq(
						sources, form=source_form, study_uid=study_uid)
				else:
					model_hdata.pop(DCMHEADER_SOURCE_INSTANCE_SEQUENCE, None)

		# If no content description provided, add label to DICOM
		if model_hdata.get(DCMHEADER_CONTENT_DESCRIPTION) is None:
			model_hdata[DCMHEADER_CONTENT_DESCRIPTION] = mlabel

		# Create timestamp for content date/time
		model_ts = datetime.datetime.now()
		model_hdata[DCMHEADER_CONTENT_DATE] = model_ts.strftime(DCM_DATE_STRFORMAT)
		model_hdata[DCMHEADER_CONTENT_TIME] = model_ts.strftime(DCM_TIME_STRFORMAT)
		
		# Display color
		if stl_file_colors.get(mlabel):
			model_hdata[DCMHEADER_RECOMMENDED_DISPLAY_COLOR_VALUE] = list(
				CIELabColor(*rgb2cielab(hex2rgb(stl_file_colors.get(mlabel)))).value)

		# Encode file to DICOM
		dcm_model = dcm_encode_stl(model_hdata, model_stream, stl_units=stl_units)

		# Add private headers
		if privateheaders_blocks:

			# Iterate through private headers block
			for _blk in privateheaders_blocks:

				if len(_blk) != 2:
					raise ValueError(('Invalid private headers block: "%s". Blocks must be composed of two elements, '
						+ 'the block prefix (as an integer) and the header label.') % str(blk))

				blk = dcm_model.private_block(_blk[0], _blk[1], create=True)
				if callable(privateheaders_callback):
					privateheaders_callback(visblk, mlabel, dcm_model)

		# Invoke presave callback
		if callable(presave_callback):
			presave_callback(mlabel, dcm_model)

		# Create stream
		dcm_model_stream = BytesIO()
		dcm_model.save_as(dcm_model_stream)
		dcm_model_stream.seek(0)

		# Upload to Sonador
		if not dry_run:
			sx.pacs.upload_image(dcm_model_stream)
			logger.info('patient=%s series=%s/%d: DCM upload for STL model "%s" successful' 
				  % (sx.model_patient.patientid, sx.pk, i+1, mlabel))
		else:
			logger.info('Dry Run: patient=%s series=%s/%d: DCM STL model "%s" processed successfully'
				% (sx.model_patient.patientid, sx.pk, i+1, mlabel))
			logger.debug('DICOM for patient=%s series=%s/%d model="%s"\n%s' % (
				sx.model_patient.patientid, sx.pk, i+1, mlabel, str(dcm_model)
			))

	# Add study metadata to the hcache (if not already present)
	if not hcache.get(sx.parent.hmeta_key):
		hcache[sx.parent.hmeta_key] = sx.parent.hmeta

	# Add series metadata to the hcache
	hmeta_sx = DicomMetaKey(IMAGING_SERVER_RESOURCE_SERIES, DCMHEADER_SERIES_INSTANCE_UID, m3d_series_uid)
	hcache[hmeta_sx] = DicomMeta(
		sx_hdata.get(DCMHEADER_SERIES_DESCRIPTION), sx_hdata.get(DCMHEADER_MODALITY), meta=hmeta_sx)

	return hcache