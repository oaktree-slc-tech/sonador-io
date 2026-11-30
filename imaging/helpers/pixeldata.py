'''	Pixel data of encoded DICOM images: how intensities are stored and how the stored values are compressed.

	An image stores integers; the pixel value rescale (RescaleIntercept, RescaleSlope) maps them to
	intensities such as Hounsfield units. A program that computes an image from others (a resampled copy,
	a reformat, a rendered figure) has to choose a stored representation that holds every intensity, write
	the pixel attributes that describe it, and optionally compress the pixel data with a transfer syntax
	the readers of the image can decode. These helpers make those choices and record them:

	* `dcm_pixel_representation` chooses the rescale, signedness and BitsStored for a range of intensities,
		keeping the rescale of a source image when it can; `dcm_stored_pixel_container` adjusts the result
		to what the SOP class and the decoders allow; `dcm_stored_pixel_values` converts an array.
	* `dcm_compression_transfer_syntax` resolves a compression name; `dcm_compression_backends` and
		`dcm_supported_compressions` report the encoders installed (pydicom encoding plugins, imagecodecs);
		`dcm_check_compression_sop_class` and `dcm_check_compression_representation` reject or adjust what a
		syntax cannot hold; `dcm_encode_pixel_data` compresses the pixel data of a dataset.
	* `dcm_lossy_compression_history` carries the lossy compression history of a source image forward.
	* `dcm_copy_private_blocks` copies the private blocks of named private creators between datasets.

	The helpers work on numpy arrays, pydicom datasets and tag dictionaries and make no request. The
	constants are in `sonador.apisettings.image`.
'''
import copy, inspect, logging
from collections import OrderedDict, namedtuple

import numpy as np

from pydicom.encaps import encapsulate
from pydicom.pixels import get_encoder
from pydicom.uid import UID, RE_VALID_UID, ExplicitVRLittleEndian, \
	JPEGBaseline8Bit, JPEGLossless, JPEGLosslessSV1, JPEGLSNearLossless, JPEG2000Lossless, JPEG2000

from client.utils.object import pick

from ...dcmcompat import dcm_set_original_encoding
from ...apisettings import DCMHEADER_PIXEL_REPRESENTATION, DCMHEADER_BITS_STORED, DCMHEADER_IMG_PIXELDATA
from ...apisettings.image import DCMHEADER_RESCALE_INTERCEPT, DCMHEADER_RESCALE_SLOPE, \
	DCMHEADER_LOSSY_IMAGE_COMPRESSION, DCMHEADER_LOSSY_IMAGE_COMPRESSION_RATIO, DCMHEADER_LOSSY_IMAGE_COMPRESSION_METHOD, \
	DCM_LOSSY_IMAGE_COMPRESSION_NONE, DCM_LOSSY_IMAGE_COMPRESSION_LOSSY, \
	DCM_SOP_CLASSES_16_BIT, DCM_SOP_CLASSES_16_BIT_MIN_BITS_STORED, DCM_MIN_BITS_STORED, \
	DCM_RESCALE_OVERFLOW_ADAPT, DCM_RESCALE_OVERFLOW_RAISE, \
	DCM_COMPRESSION_TRANSFER_SYNTAXES, DCM_COMPRESSION_ALIASES, DCM_TRANSFER_SYNTAX_LOSSY_METHODS, DCM_TRANSFER_SYNTAX_MAX_BITS, \
	DCM_ENCODING_BACKEND_NATIVE, DCM_ENCODING_BACKEND_PYDICOM, DCM_ENCODING_BACKEND_IMAGECODECS, \
	DCM_PYDICOM_ENCODING_PLUGINS, DCM_PYDICOM_ENCODER_OPTIONS, DCM_IMAGECODECS_CODECS, \
	DCM_JLS_ERROR_DEFAULT, DCM_J2K_PSNR_DEFAULT, DCM_JPEG_QUALITY_DEFAULT

logger = logging.getLogger(__name__)


# Stored pixel representation of an image: rescale, signedness, BitsStored, numpy dtype, the range of the
# stored values and whether the rescale of the source was preserved
PixelRepresentation = namedtuple('PixelRepresentation',
	('intercept', 'slope', 'unsigned', 'bits_stored', 'dtype', 'stored_min', 'stored_max', 'preserved'))


def dcm_tag_float(value):
	'''	Number held by a DICOM tag value as the tags of the imaging server or a dataset give it.

		@input value (str, number or None): the tag value
		@returns float, or None when the value is absent, empty or not a number
	'''
	try:
		return float(str(value).strip()) if value is not None and str(value).strip() != '' else None
	except (TypeError, ValueError):
		return None


def dcm_tag_int(value):
	'''	Integer held by a DICOM tag value as the tags of the imaging server or a dataset give it.

		@input value (str, number or None): the tag value
		@returns int, or None when the value is absent, empty or not a number
	'''
	fval = dcm_tag_float(value)
	return int(fval) if fval is not None else None


def dcm_tag_list(value):
	'''	Values of a possibly multi-valued DICOM tag.

		@input value (str, list, tuple, scalar or None): a backslash-separated string of the imaging
			server, a sequence, or a single value
		@returns list of str, empty for None
	'''
	if value is None:
		return []
	if isinstance(value, str):
		return [v.strip() for v in value.split('\\') if v.strip() != '']
	if isinstance(value, (list, tuple)):
		return [str(v) for v in value]
	return [str(value)]


def dcm_stored_range(bits_stored, unsigned):
	'''	Smallest and largest stored value of a pixel representation.

		@input bits_stored (int): BitsStored
		@input unsigned (bool): whether the stored values are unsigned
		@returns tuple (int, int)
	'''
	if unsigned:
		return 0, 2**bits_stored - 1
	return -(2**(bits_stored - 1)), 2**(bits_stored - 1) - 1


def dcm_bits_needed(smin, smax, unsigned):
	'''	BitsStored needed to hold a range of stored values.

		@input smin (int): smallest stored value
		@input smax (int): largest stored value
		@input unsigned (bool): whether the values are stored unsigned
		@returns int
	'''
	if unsigned:
		return max(1, int(np.ceil(np.log2(smax + 1))) if smax > 0 else 1)
	bits_neg = int(np.ceil(np.log2(-smin))) + 1 if smin < 0 else 1
	bits_pos = int(np.ceil(np.log2(smax + 1))) + 1 if smax > 0 else 1
	return max(1, bits_neg, bits_pos)


def dcm_pixel_representation(vmin, vmax, src_tags=None, preserve_rescale=True, rescale_overflow=DCM_RESCALE_OVERFLOW_ADAPT,
		max_bits=16):
	'''	Stored pixel representation for a range of intensities: RescaleIntercept, RescaleSlope, signedness
		and BitsStored chosen so that every intensity is representable. Values are never saturated to the
		range of a source image: the representation is widened, re-derived or rejected.

		The representations are tried in this order:

		1. With `preserve_rescale` the intercept and slope of the source are kept (a negative slope
		   included) and the signedness and BitsStored are widened as needed: a source stored as unsigned
		   12 bit whose intensities need 13 bits is stored as unsigned 13 bit.
		2. Signed `max_bits` bit intensities with RescaleIntercept 0 and RescaleSlope 1, when the source
		   has no rescale, `preserve_rescale` is False, or the stored values of step 1 exceed `max_bits`.
		3. RescaleIntercept at the minimum and a RescaleSlope covering the range as unsigned `max_bits`
		   bit (quantized, logged as a warning).

		@input vmin (number): smallest intensity
		@input vmax (number): largest intensity
		@input src_tags (dict, default=None): headers of the source image (RescaleIntercept, RescaleSlope,
			PixelRepresentation, BitsStored)
		@input preserve_rescale (bool, default=True): keep the rescale of the source when possible
		@input rescale_overflow (str, default="adapt"): "adapt" falls through the steps; "raise" raises at
			the first step whose stored values overflow: with `preserve_rescale` as soon as the rescale of
			the source cannot be kept, else when the identity rescale overflows
		@input max_bits (int, default=16): largest BitsStored of the stored values

		@returns PixelRepresentation: its dtype is 8 bit for at most 8 stored bits, else 16 bit;
			`dcm_stored_pixel_container` adjusts it to the SOP class and the decoders
		@raises ValueError for an unknown `rescale_overflow`, and with "raise" for a representation that
			does not hold the intensities
	'''
	src_tags = src_tags or {}
	if rescale_overflow not in (DCM_RESCALE_OVERFLOW_ADAPT, DCM_RESCALE_OVERFLOW_RAISE):
		raise ValueError('Invalid rescale_overflow: %s. "%s" or "%s" expected.' % (
			rescale_overflow, DCM_RESCALE_OVERFLOW_ADAPT, DCM_RESCALE_OVERFLOW_RAISE))

	vmin, vmax = float(vmin), float(vmax)

	intercept = dcm_tag_float(src_tags.get(DCMHEADER_RESCALE_INTERCEPT))
	slope = dcm_tag_float(src_tags.get(DCMHEADER_RESCALE_SLOPE))
	src_representation = dcm_tag_int(src_tags.get(DCMHEADER_PIXEL_REPRESENTATION))
	src_unsigned = src_representation == 0 if src_representation is not None else None
	src_bits = min(max(dcm_tag_int(src_tags.get(DCMHEADER_BITS_STORED)) or 0, 0), max_bits)

	def representation(intercept, slope, unsigned, bits_stored, preserved):
		dtype = (np.uint8 if unsigned else np.int8) if bits_stored <= 8 else (np.uint16 if unsigned else np.int16)
		smin, smax = dcm_stored_range(bits_stored, unsigned)
		return PixelRepresentation(float(intercept), float(slope), bool(unsigned), int(bits_stored), dtype, smin, smax, bool(preserved))

	# Rescale of the source, widened as needed. A negative slope reverses the order of the stored endpoints.
	if preserve_rescale and intercept is not None and slope:
		smin, smax = sorted(int(np.rint((v - intercept) / slope)) for v in (vmin, vmax))

		if src_unsigned is not False and smin >= 0 and smax <= 2**max_bits - 1:
			return representation(intercept, slope, True, min(max(src_bits, dcm_bits_needed(smin, smax, True)), max_bits), True)

		if smin >= -(2**(max_bits - 1)) and smax <= 2**(max_bits - 1) - 1:
			return representation(intercept, slope, False,
				min(max(src_bits if src_unsigned is False else 0, dcm_bits_needed(smin, smax, False)), max_bits), True)

		message = ('intensities %g..%g need stored values %d..%d which do not fit %d bit with the rescale of the source '
			+ '(intercept %g, slope %g)') % (vmin, vmax, smin, smax, max_bits, intercept, slope)
		if rescale_overflow == DCM_RESCALE_OVERFLOW_RAISE:
			raise ValueError('Unable to preserve the pixel representation of the source: %s.' % message)
		logger.warning('Pixel representation of the source not preserved: %s; the intensities are stored with a derived rescale' % message)

	# Identity rescale: signed intensities
	smin, smax = int(np.rint(vmin)), int(np.rint(vmax))
	if smin >= -(2**(max_bits - 1)) and smax <= 2**(max_bits - 1) - 1:
		return representation(0.0, 1.0, False, max_bits, False)

	# Derived rescale covering the range (quantized when the range exceeds the stored values)
	message = 'intensities %g..%g exceed the %d bit stored values' % (vmin, vmax, max_bits)
	if rescale_overflow == DCM_RESCALE_OVERFLOW_RAISE:
		raise ValueError('Unable to store the image: %s.' % message)

	slope = max(1.0, (vmax - vmin) / float(2**max_bits - 1))
	logger.warning('%s; stored with RescaleIntercept %g and RescaleSlope %g (quantization step %g)' % (message, vmin, slope, slope))
	return representation(vmin, slope, True, max_bits, False)


def dcm_stored_pixel_container(representation, sop_class_uid=None):
	'''	Pixel representation adjusted to the pixel container the SOP class and the decoders allow.
		BitsAllocated follows BitsStored (8 bit samples for at most 8 stored bits, 16 bit otherwise) so that
		the pixel attributes, the samples and the decoders agree. A representation of fewer than 8 bits is
		widened to 8 (`DCM_MIN_BITS_STORED`). The classes of `DCM_SOP_CLASSES_16_BIT` (CT Image Storage)
		require BitsAllocated 16 and BitsStored 12 to 16: a narrower representation is widened to 12 bits in
		a 16 bit container for them. Widening never saturates.

		@input representation (PixelRepresentation): see `dcm_pixel_representation`
		@input sop_class_uid (str, default=None): SOP class of the instances written

		@returns PixelRepresentation
	'''
	bits = max(representation.bits_stored, DCM_MIN_BITS_STORED)
	if sop_class_uid is not None and str(sop_class_uid) in DCM_SOP_CLASSES_16_BIT:
		bits, wide = max(bits, DCM_SOP_CLASSES_16_BIT_MIN_BITS_STORED), True
	else:
		wide = bits > 8

	unsigned = representation.unsigned
	dtype = (np.uint16 if unsigned else np.int16) if wide else (np.uint8 if unsigned else np.int8)
	smin, smax = dcm_stored_range(bits, unsigned)
	return representation._replace(bits_stored=bits, dtype=dtype, stored_min=smin, stored_max=smax)


def dcm_stored_pixel_values(arr, representation):
	'''	Stored values of an array of intensities for a pixel representation: (value - intercept) / slope
		rounded to the nearest integer.

		@input arr (numpy.ndarray): intensities
		@input representation (PixelRepresentation): representation that covers the intensities

		@returns numpy.ndarray of `representation.dtype`
		@raises ValueError for values outside the representation, which are never saturated
	'''
	stored = np.rint((np.asarray(arr).astype(np.float64) - representation.intercept) / representation.slope)
	if stored.size and (stored.min() < representation.stored_min or stored.max() > representation.stored_max):
		raise ValueError('Stored values %d..%d exceed the pixel representation %d..%d (%d bit %s).' % (
			stored.min(), stored.max(), representation.stored_min, representation.stored_max,
			representation.bits_stored, 'unsigned' if representation.unsigned else 'signed'))

	return stored.astype(representation.dtype)


def dcm_lossy_compression_history(src_tags=None, transfer_syntax=None, ratio=None):
	'''	LossyImageCompression, LossyImageCompressionRatio and LossyImageCompressionMethod of an image
		computed from a source image: the history of the source (a source that was lossy compressed stays
		"01", its ratios and methods are carried forward; PS3.3 C.7.6.1.1.5) followed by the step of the
		encoding when `transfer_syntax` is a lossy transfer syntax.

		@input src_tags (dict, default=None): headers of the source image
		@input transfer_syntax (pydicom UID, default=None): transfer syntax of the image written
		@input ratio (float, default=None): compression ratio of the image written (uncompressed bytes /
			compressed bytes), recorded for a lossy transfer syntax

		@returns dict: the headers to write
	'''
	src_tags = src_tags or {}
	lossy = str(src_tags.get(DCMHEADER_LOSSY_IMAGE_COMPRESSION) or '').strip() == DCM_LOSSY_IMAGE_COMPRESSION_LOSSY
	ratios = dcm_tag_list(src_tags.get(DCMHEADER_LOSSY_IMAGE_COMPRESSION_RATIO))
	methods = dcm_tag_list(src_tags.get(DCMHEADER_LOSSY_IMAGE_COMPRESSION_METHOD))

	method = DCM_TRANSFER_SYNTAX_LOSSY_METHODS.get(transfer_syntax) if transfer_syntax else None
	if method:
		lossy = True
		methods.append(method)
		if ratio:
			ratios.append('%.2f' % float(ratio))

	hdata = {DCMHEADER_LOSSY_IMAGE_COMPRESSION: DCM_LOSSY_IMAGE_COMPRESSION_LOSSY if lossy else DCM_LOSSY_IMAGE_COMPRESSION_NONE}
	if lossy and ratios:
		hdata[DCMHEADER_LOSSY_IMAGE_COMPRESSION_RATIO] = [float(v) for v in ratios]
	if lossy and methods:
		hdata[DCMHEADER_LOSSY_IMAGE_COMPRESSION_METHOD] = methods

	return hdata


def dcm_compression_transfer_syntax(dcm_compression):
	'''	Transfer syntax of a compression option.

		@input dcm_compression (pydicom UID, str or None): None or Explicit VR Little Endian for
			uncompressed pixel data, a transfer syntax of `DCM_COMPRESSION_TRANSFER_SYNTAXES`, or an alias
			of `DCM_COMPRESSION_ALIASES` ("rle", "deflate"/"zlib", "jpeg-lossless"/"huffman", "jpeg-ls",
			"jpeg-ls-near", "jpeg2000", "jpeg2000-lossy", "htj2k", "jpeg"/"dct", "jpeg-baseline", "none")

		@returns pydicom.uid.UID, or None for uncompressed
		@raises ValueError for a compression that is not offered
	'''
	if dcm_compression is None:
		return None

	if isinstance(dcm_compression, str):
		alias = dcm_compression.strip().lower()
		if alias in DCM_COMPRESSION_ALIASES:
			return DCM_COMPRESSION_ALIASES[alias]

	transfer_syntax = UID(str(dcm_compression).strip()) if RE_VALID_UID.match(str(dcm_compression).strip()) else None
	if transfer_syntax == ExplicitVRLittleEndian:
		return None
	if transfer_syntax not in DCM_COMPRESSION_TRANSFER_SYNTAXES:
		raise ValueError('Unsupported compression: %s. Use None, one of %s or a transfer syntax among %s.' % (
			dcm_compression, ', '.join('"%s"' % a for a in sorted(k for k in DCM_COMPRESSION_ALIASES if k)),
			', '.join(ts.name for ts in DCM_COMPRESSION_TRANSFER_SYNTAXES)))

	return transfer_syntax


def _imagecodecs():
	'''	The imagecodecs module when installed.

		@returns module or None
	'''
	try:
		import imagecodecs
	except ImportError:
		return None
	return imagecodecs


def _imagecodecs_available(codec):
	'''	Whether an imagecodecs codec (e.g. "jpeg2k") is installed with an encoder that takes the sample
		precision (`bitspersample`). The precision of a codestream must equal BitsStored; an encoder that
		cannot be told it writes the width of the array, so it is not offered.

		@returns bool
	'''
	imagecodecs = _imagecodecs()
	if imagecodecs is None:
		return False
	codec_cls = getattr(imagecodecs, codec.upper(), None)
	encoder = getattr(imagecodecs, '%s_encode' % codec, None)
	if codec_cls is None or not getattr(codec_cls, 'available', False) or encoder is None:
		return False
	try:
		return 'bitspersample' in inspect.signature(encoder).parameters
	except (TypeError, ValueError):
		return 'bitspersample' in (encoder.__doc__ or '')


def dcm_compression_backends(transfer_syntax):
	'''	Encoders installed for a transfer syntax, in order of preference: "pydicom:<plugin>" for each
		available pydicom encoding plugin (gdcm, pydicom, pyjpegls, pylibjpeg), "imagecodecs" when the
		imagecodecs codec of the syntax is installed, "native" for the syntaxes pydicom writes itself
		(uncompressed, deflated).

		@input transfer_syntax (pydicom UID or None): the transfer syntax, None for uncompressed
		@returns list of str: empty when the transfer syntax cannot be produced
	'''
	if transfer_syntax is None or not UID(transfer_syntax).is_encapsulated:
		return [DCM_ENCODING_BACKEND_NATIVE]

	backends = []
	try:
		encoder = get_encoder(transfer_syntax)
		backends.extend('%s:%s' % (DCM_ENCODING_BACKEND_PYDICOM, plugin) for plugin in encoder.available_plugins)
	except NotImplementedError:
		pass

	codec = DCM_IMAGECODECS_CODECS.get(transfer_syntax)
	if codec and _imagecodecs_available(codec):
		backends.append(DCM_ENCODING_BACKEND_IMAGECODECS)

	return backends


def dcm_supported_compressions():
	'''	Transfer syntaxes pixel data can be compressed with and the encoders installed for each
		(`dcm_compression_backends`).

		@returns OrderedDict: `{pydicom UID or None (uncompressed): tuple of backend names}`; a syntax with
			no encoder has an empty tuple
	'''
	support = OrderedDict()
	support[None] = tuple(dcm_compression_backends(None))
	for transfer_syntax in DCM_COMPRESSION_TRANSFER_SYNTAXES:
		support[transfer_syntax] = tuple(dcm_compression_backends(transfer_syntax))
	return support


def dcm_select_compression_backend(transfer_syntax, encoding_plugin=None):
	'''	Encoder used for a transfer syntax.

		@input transfer_syntax (pydicom UID or None): the transfer syntax
		@input encoding_plugin (str, default=None): a pydicom encoding plugin (gdcm, pydicom, pyjpegls,
			pylibjpeg) or "imagecodecs"; None selects the first installed backend

		@returns str: a backend name of `dcm_compression_backends`
		@raises ValueError when no encoder is installed for the syntax, or the requested one is not
	'''
	backends = dcm_compression_backends(transfer_syntax)
	if not backends:
		raise ValueError(('No encoder installed for %s. Install a pydicom encoding plugin (%s) or imagecodecs, '
			+ 'or choose another compression (`dcm_supported_compressions`).') % (
			UID(transfer_syntax).name, ', '.join(DCM_PYDICOM_ENCODING_PLUGINS)))

	if not encoding_plugin:
		return backends[0]

	backend = encoding_plugin if encoding_plugin == DCM_ENCODING_BACKEND_IMAGECODECS \
		else '%s:%s' % (DCM_ENCODING_BACKEND_PYDICOM, encoding_plugin)
	if backend not in backends:
		raise ValueError('Encoding plugin %s is not available for %s. Installed: %s.' % (
			encoding_plugin, UID(transfer_syntax).name, ', '.join(backends)))

	return backend


def dcm_check_compression_sop_class(transfer_syntax, sop_class_uid):
	'''	Ensure that a transfer syntax is allowed for the image module of a SOP class: the 8 bit JPEG baseline
		syntax stores BitsAllocated 8, which the classes of `DCM_SOP_CLASSES_16_BIT` (CT Image Storage) do
		not allow.

		@input transfer_syntax (pydicom UID or None): the transfer syntax
		@input sop_class_uid (str or None): SOP class of the instances written

		@returns None
		@raises ValueError when the class does not allow the syntax
	'''
	if transfer_syntax is None or sop_class_uid is None:
		return

	bits = DCM_TRANSFER_SYNTAX_MAX_BITS.get(transfer_syntax)
	if bits is not None and bits <= 8 and str(sop_class_uid) in DCM_SOP_CLASSES_16_BIT:
		raise ValueError('%s stores 8 bit samples (BitsAllocated 8), which %s does not allow (BitsAllocated 16). Use "jpeg" '
			'(12 bit) or a 16 bit capable compression, or encode the image with a SOP class that allows 8 bit samples '
			'(e.g. Secondary Capture Image Storage).' % (UID(transfer_syntax).name, UID(str(sop_class_uid)).name))


def dcm_check_compression_representation(transfer_syntax, representation):
	'''	Pixel representation to store for a transfer syntax. The JPEG (DCT) syntaxes hold unsigned samples
		of a fixed precision (PS3.5 Table 8.2.1-1): 8 bits for baseline (BitsAllocated 8) and 12 bits for
		extended (BitsAllocated 16). A representation of fewer bits is widened to that precision so that the
		pixel attributes match the codestream. The other syntaxes store the representation as given.

		@input transfer_syntax (pydicom UID or None): the transfer syntax
		@input representation (PixelRepresentation): the representation of the stored values

		@returns PixelRepresentation
		@raises ValueError for a signed representation or one of more bits than the syntax holds
	'''
	if transfer_syntax is None:
		return representation

	bits = DCM_TRANSFER_SYNTAX_MAX_BITS.get(transfer_syntax)
	if bits is None:
		return representation

	if representation.bits_stored > bits or not representation.unsigned:
		raise ValueError('%s requires unsigned stored values of at most %d bits; the image needs %d bit %s values. '
			'Use a 16 bit capable compression (RLE, JPEG-LS, JPEG 2000, HTJ2K, JPEG Lossless, deflate).' % (
			UID(transfer_syntax).name, bits, representation.bits_stored, 'unsigned' if representation.unsigned else 'signed'))

	smin, smax = dcm_stored_range(bits, True)
	return representation._replace(bits_stored=bits, dtype=np.uint8 if bits <= 8 else np.uint16, stored_min=smin, stored_max=smax)


def _imagecodecs_encode_frame(transfer_syntax, arr, bits_stored, options):
	'''	Encode one frame with the imagecodecs codec of a transfer syntax (`DCM_IMAGECODECS_CODECS`).

		@returns bytes
		@raises ValueError for signed samples given to an encoder that takes unsigned ones, and for an
			option the encoder does not take
	'''
	imagecodecs = _imagecodecs()
	codec = DCM_IMAGECODECS_CODECS[transfer_syntax]
	unsigned = arr.dtype.kind == 'u'

	if codec in ('jpegls', 'jpeg8') and not unsigned:
		raise ValueError('%s via imagecodecs requires unsigned stored values (signed %s given). Use RLE, JPEG 2000, HTJ2K or '
			'deflate for signed values, the pyjpegls plugin for signed JPEG-LS, or preserve_rescale=True with an unsigned source.'
			% (UID(transfer_syntax).name, arr.dtype))

	if codec == 'jpeg8' and transfer_syntax in (JPEGLosslessSV1, JPEGLossless):
		# Lossless JPEG (ITU T.81 process 14, SOF3) with first-order prediction, as selection value 1 requires
		return imagecodecs.jpeg8_encode(arr, lossless=True, predictor=1, bitspersample=bits_stored)

	if codec == 'jpegls':
		near = int(options.get('jls_error', DCM_JLS_ERROR_DEFAULT)) if transfer_syntax == JPEGLSNearLossless else 0
		return imagecodecs.jpegls_encode(arr, level=near, bitspersample=bits_stored)

	if codec == 'jpeg2k':
		lossless = transfer_syntax == JPEG2000Lossless
		if not lossless and 'j2k_cr' in options:
			raise ValueError('imagecodecs encodes JPEG 2000 by target PSNR (j2k_psnr), not by compression ratio (j2k_cr). '
				'Install pylibjpeg-openjpeg to use j2k_cr.')
		psnr = options.get('j2k_psnr', DCM_J2K_PSNR_DEFAULT)
		psnr = float(psnr[0] if isinstance(psnr, (list, tuple)) else psnr)
		return imagecodecs.jpeg2k_encode(arr, level=0 if lossless else psnr, codecformat='j2k',
			bitspersample=bits_stored, reversible=lossless)

	if codec == 'htj2k':
		return imagecodecs.htj2k_encode(arr, level=0, bitspersample=bits_stored, reversible=True)

	if codec == 'jpeg8':
		quality = int(options.get('jpeg_quality', DCM_JPEG_QUALITY_DEFAULT))
		# The representation was widened to the precision of the syntax (dcm_check_compression_representation)
		if transfer_syntax == JPEGBaseline8Bit:
			return imagecodecs.jpeg8_encode(arr.astype(np.uint8), level=quality)
		return imagecodecs.jpeg8_encode(arr, level=quality, bitspersample=bits_stored)

	raise ValueError('No imagecodecs encoder for %s' % UID(transfer_syntax).name)


def dcm_encode_pixel_data(dcm, arr, transfer_syntax=None, encoding_plugin=None, options=None):
	'''	Store the pixel data of a single-frame image dataset with a transfer syntax. The dataset holds the
		native pixel data of `arr` and its pixel attributes (BitsStored, PixelRepresentation) when called,
		as `array2dcmimg` writes them. The SOP instance UID of the dataset is kept.

		* None: native pixel data, the transfer syntax of the dataset is left as it is
		* Deflated Explicit VR Little Endian: native pixel data, the whole dataset is deflated when saved
		* encapsulated transfer syntaxes: the frame is compressed with a pydicom encoding plugin or
		  imagecodecs (`dcm_compression_backends`) and encapsulated

		@input dcm (pydicom.dataset.Dataset): dataset of the image
		@input arr (numpy.ndarray): stored values of the image (rows x columns)
		@input transfer_syntax (pydicom UID or None): see `dcm_compression_transfer_syntax`
		@input encoding_plugin (str, default=None): pydicom encoding plugin (gdcm, pydicom, pyjpegls,
			pylibjpeg) or "imagecodecs"; None uses the first installed backend
		@input options (dict, default=None): codec parameters: `jls_error` (JPEG-LS near-lossless maximum
			error), `j2k_psnr` (JPEG 2000 lossy target PSNR in dB, a number or a list of quality layers) or
			`j2k_cr` (compression ratio(s), pylibjpeg only), `jpeg_quality` (JPEG baseline/extended quality
			1-100). Scalars are accepted for every backend and converted to the shape the encoder requires.

		@returns int: number of bytes of the encoded pixel data (native size when not encapsulated)
		@raises ValueError when no encoder is installed for the syntax or the encoder rejects the samples
	'''
	options = dict(options or {})

	if transfer_syntax is None:
		return arr.nbytes

	transfer_syntax = UID(transfer_syntax)
	if not transfer_syntax.is_encapsulated:
		dcm.file_meta.TransferSyntaxUID = transfer_syntax
		dcm_set_original_encoding(dcm)
		return arr.nbytes

	backend = dcm_select_compression_backend(transfer_syntax, encoding_plugin)
	if backend == DCM_ENCODING_BACKEND_IMAGECODECS:
		frame = _imagecodecs_encode_frame(transfer_syntax, arr, int(getattr(dcm, DCMHEADER_BITS_STORED)), options)
		dcm.file_meta.TransferSyntaxUID = transfer_syntax
		setattr(dcm, DCMHEADER_IMG_PIXELDATA, encapsulate([frame]))
		dcm[DCMHEADER_IMG_PIXELDATA].is_undefined_length = True
	else:
		# pydicom encoders: the lossy syntaxes need their quality parameter, else pyjpegls/pylibjpeg encode
		# losslessly under a lossy transfer syntax
		kwargs = pick(options, DCM_PYDICOM_ENCODER_OPTIONS)
		if transfer_syntax == JPEGLSNearLossless:
			kwargs.setdefault('jls_error', DCM_JLS_ERROR_DEFAULT)
		if transfer_syntax == JPEG2000 and 'j2k_cr' not in kwargs and 'j2k_psnr' not in kwargs:
			kwargs['j2k_psnr'] = DCM_J2K_PSNR_DEFAULT
		# pylibjpeg takes the JPEG 2000 quality layers as lists
		for option in ('j2k_psnr', 'j2k_cr'):
			if option in kwargs and not isinstance(kwargs[option], (list, tuple)):
				kwargs[option] = [kwargs[option]]
		plugin = backend.split(':', 1)[1]
		dcm.compress(transfer_syntax, arr, encoding_plugin=plugin, generate_instance_uid=False, **kwargs)

	dcm_set_original_encoding(dcm)
	return len(getattr(dcm, DCMHEADER_IMG_PIXELDATA))


def dcm_copy_private_blocks(src_ds, dst_ds, creators):
	'''	Copy the private blocks of the given private creators from one dataset to another. The elements
		are added to the block the creator is given in the destination, which may be a different block
		slot than in the source.

		@input src_ds (pydicom.dataset.Dataset): dataset the blocks are read from
		@input dst_ds (pydicom.dataset.Dataset): dataset the blocks are added to
		@input creators (iterable of str): private creator identifiers (e.g. "ACME PLANNING 1.0")

		@returns int: number of elements copied
	'''
	creators = set(str(c).strip() for c in (creators or ()))
	copied = 0

	for creator_el in [el for el in src_ds if el.tag.is_private and el.tag.element < 0x0100]:
		creator = str(creator_el.value).strip()
		if creator not in creators:
			continue

		group, slot = creator_el.tag.group, creator_el.tag.element
		block = dst_ds.private_block(group, creator, create=True)

		for el in src_ds:
			if el.tag.group == group and (el.tag.element >> 8) == slot and el.tag.element >= 0x0100:
				block.add_new(el.tag.element & 0xff, el.VR, copy.deepcopy(el.value))
				copied += 1

	return copied
