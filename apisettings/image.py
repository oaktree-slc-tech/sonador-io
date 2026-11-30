'''	Constants of encoded DICOM images: the headers of the pixel value rescale, of slice spacing, of the
	acquisition and of derived images; the stored pixel containers of the SOP classes; and the transfer
	syntaxes a pixel data element can be compressed with, their aliases, encoders and lossy parameters.
	Used by `sonador.imaging.helpers.pixeldata`.

	Compression. A compression is named by None (uncompressed Explicit VR Little Endian), a pydicom
	transfer syntax UID or one of the aliases of `DCM_COMPRESSION_ALIASES`. The syntaxes offered are those
	the common decoders read (Cornerstone3D, SimpleITK/GDCM). There is no DICOM transfer syntax for LZW,
	LZ4 or standalone Huffman coding: "huffman" maps to lossless JPEG (Huffman coded predictive coding),
	"zlib" to the deflated transfer syntax (zlib of the whole dataset), "dct" to 12 bit JPEG.
	High-Throughput JPEG 2000 is offered lossless only.
'''
from pydicom.sr.codedict import codes as dcmcodes
from pydicom.uid import RLELossless, DeflatedExplicitVRLittleEndian, JPEGBaseline8Bit, JPEGExtended12Bit, \
	JPEGLossless, JPEGLosslessSV1, JPEGLSLossless, JPEGLSNearLossless, JPEG2000Lossless, JPEG2000, HTJ2KLossless

from .base.constants import DCM_MEDIA_STORAGE_SECONDARY_CAPTURE


# Pixel value rescale (PS3.3 C.11.1): stored value x slope + intercept gives the output value
DCMHEADER_RESCALE_INTERCEPT = 'RescaleIntercept'
DCMHEADER_RESCALE_SLOPE = 'RescaleSlope'
DCMHEADER_RESCALE_TYPE = 'RescaleType'
DCM_RESCALE_TYPE_HU = 'HU'

# Slice spacing and acquisition attributes
DCMHEADER_SPACING_BETWEEN_SLICES = 'SpacingBetweenSlices'
DCMHEADER_KVP = 'KVP'
DCMHEADER_ACQUISITION_NUMBER = 'AcquisitionNumber'

# Provenance of a derived image (PS3.3 C.7.6.1.1.3, C.7.6.1.1.4)
DCMHEADER_DERIVATION_CODE_SEQUENCE = 'DerivationCodeSequence'
DCMHEADER_PURPOSE_OF_REFERENCE_CODE_SEQUENCE = 'PurposeOfReferenceCodeSequence'

# Derivation of a resampled copy (PS3.16 CID 7203) and the purpose of its source image references (CID 7202)
DCM_DERIVATION_SPATIAL_RESAMPLING = dcmcodes.DCM.SpatialResampling
DCM_PURPOSE_SOURCE_IMAGE_PROCESSING = dcmcodes.DCM.SourceImageForImageProcessingOperation

# Lossy compression history of an image (PS3.3 C.7.6.1.1.5)
DCMHEADER_LOSSY_IMAGE_COMPRESSION = 'LossyImageCompression'
DCMHEADER_LOSSY_IMAGE_COMPRESSION_RATIO = 'LossyImageCompressionRatio'
DCMHEADER_LOSSY_IMAGE_COMPRESSION_METHOD = 'LossyImageCompressionMethod'
DCM_LOSSY_IMAGE_COMPRESSION_NONE = '00'
DCM_LOSSY_IMAGE_COMPRESSION_LOSSY = '01'
DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG = 'ISO_10918_1'
DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG_LS = 'ISO_14495_1'
DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG_2000 = 'ISO_15444_1'

# CT Image Storage SOP class (PS3.4 B.5)
DCM_MEDIA_STORAGE_CT_IMAGE = '1.2.840.10008.5.1.4.1.1.2'

# Secondary Capture equipment (PS3.3 C.8.6.1): ConversionType is Type 1; "WSD" (workstation) describes
# an image computed by software from other images
DCMHEADER_CONVERSION_TYPE = 'ConversionType'
DCM_CONVERSION_TYPE_WORKSTATION = 'WSD'

# Type 1 headers a SOP class requires of an image computed by software, with the value written when the
# source of the image provides none
DCM_SOP_CLASS_REQUIRED_HEADERS = {
	DCM_MEDIA_STORAGE_SECONDARY_CAPTURE: {DCMHEADER_CONVERSION_TYPE: DCM_CONVERSION_TYPE_WORKSTATION},
}

# SOP classes whose image module fixes the pixel container: CT Image Storage requires BitsAllocated 16 and
# BitsStored 12 to 16 (PS3.3 C.8.2.1.1.4, C.8.2.1.1.5). Every other class stores 8 bit samples
# (BitsAllocated 8) when at most 8 bits are stored, 16 bit otherwise.
DCM_SOP_CLASSES_16_BIT = (DCM_MEDIA_STORAGE_CT_IMAGE,)
DCM_SOP_CLASSES_16_BIT_MIN_BITS_STORED = 12

# Smallest BitsStored written: GDCM decodes an 8 bit container only when BitsStored equals BitsAllocated,
# so a representation of fewer than 8 bits is widened to 8, which never saturates
DCM_MIN_BITS_STORED = 8

# Behaviour when intensities cannot be stored with the preferred pixel representation: fall back to the
# next representation and finally to a derived, quantizing rescale, or raise at the first one that does
# not hold the values
DCM_RESCALE_OVERFLOW_ADAPT = 'adapt'
DCM_RESCALE_OVERFLOW_RAISE = 'raise'


# Transfer syntaxes of compressed pixel data, each slice or image encoded as its own frame

DCM_COMPRESSION_TRANSFER_SYNTAXES = (
	DeflatedExplicitVRLittleEndian,  # zlib, lossless, whole dataset
	RLELossless,                     # PackBits run length, lossless
	JPEGLosslessSV1,                 # lossless JPEG (Huffman, first-order prediction), process 14 SV1
	JPEGLossless,                    # lossless JPEG, process 14
	JPEGLSLossless,                  # JPEG-LS lossless
	JPEGLSNearLossless,              # JPEG-LS near-lossless (bounded error, lossy)
	JPEG2000Lossless,                # JPEG 2000 reversible wavelet, lossless
	JPEG2000,                        # JPEG 2000 irreversible wavelet, lossy
	HTJ2KLossless,                   # High-Throughput JPEG 2000 (Part 15), lossless
	JPEGExtended12Bit,               # JPEG DCT 12 bit, lossy
	JPEGBaseline8Bit,                # JPEG DCT 8 bit, lossy
)

DCM_COMPRESSION_ALIASES = {
	'none': None, 'uncompressed': None, 'explicit': None,
	'deflate': DeflatedExplicitVRLittleEndian, 'deflated': DeflatedExplicitVRLittleEndian, 'zlib': DeflatedExplicitVRLittleEndian,
	'rle': RLELossless,
	'jpeg-lossless': JPEGLosslessSV1, 'jpeg-lossless-sv1': JPEGLosslessSV1, 'huffman': JPEGLosslessSV1,
	'jpeg-lossless-p14': JPEGLossless,
	'jpeg-ls': JPEGLSLossless, 'jpegls': JPEGLSLossless,
	'jpeg-ls-near': JPEGLSNearLossless, 'jpegls-near': JPEGLSNearLossless,
	'jpeg2000': JPEG2000Lossless, 'j2k': JPEG2000Lossless,
	'jpeg2000-lossy': JPEG2000, 'j2k-lossy': JPEG2000,
	'htj2k': HTJ2KLossless, 'htj2k-lossless': HTJ2KLossless,
	'jpeg': JPEGExtended12Bit, 'dct': JPEGExtended12Bit, 'jpeg-12': JPEGExtended12Bit,
	'jpeg-baseline': JPEGBaseline8Bit, 'jpeg-8': JPEGBaseline8Bit,
}

# Lossy transfer syntaxes and the LossyImageCompressionMethod recorded for them
DCM_TRANSFER_SYNTAX_LOSSY_METHODS = {
	JPEGBaseline8Bit: DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG,
	JPEGExtended12Bit: DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG,
	JPEGLSNearLossless: DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG_LS,
	JPEG2000: DCM_LOSSY_IMAGE_COMPRESSION_METHOD_JPEG_2000,
}

# Sample precision of the DCT based JPEG syntaxes (PS3.5 Table 8.2.1-1): unsigned samples of exactly 8 bits
# (baseline, BitsAllocated 8) or 12 bits (extended, BitsAllocated 16)
DCM_TRANSFER_SYNTAX_MAX_BITS = {
	JPEGBaseline8Bit: 8,
	JPEGExtended12Bit: 12,
}

# Encoders: pydicom encoding plugins (RLE: pydicom/gdcm/pylibjpeg, JPEG-LS: pyjpegls, JPEG 2000:
# pylibjpeg-openjpeg) and the imagecodecs codecs that fill the gaps (lossless JPEG, JPEG 2000, HTJ2K,
# JPEG-LS, 8/12 bit JPEG). The imagecodecs JPEG-LS and JPEG encoders take unsigned samples only.
DCM_ENCODING_BACKEND_NATIVE = 'native'
DCM_ENCODING_BACKEND_PYDICOM = 'pydicom'
DCM_ENCODING_BACKEND_IMAGECODECS = 'imagecodecs'
DCM_PYDICOM_ENCODING_PLUGINS = ('gdcm', 'pydicom', 'pyjpegls', 'pylibjpeg')
DCM_PYDICOM_ENCODER_OPTIONS = ('jls_error', 'j2k_cr', 'j2k_psnr')

DCM_IMAGECODECS_CODECS = {
	JPEGLosslessSV1: 'jpeg8',  # libjpeg-turbo 3 lossless mode (SOF3), predictor 1
	JPEGLossless: 'jpeg8',
	JPEGLSLossless: 'jpegls',
	JPEGLSNearLossless: 'jpegls',
	JPEG2000Lossless: 'jpeg2k',
	JPEG2000: 'jpeg2k',
	HTJ2KLossless: 'htj2k',
	JPEGExtended12Bit: 'jpeg8',
	JPEGBaseline8Bit: 'jpeg8',
}

# Defaults of the lossy codec parameters: JPEG-LS maximum sample error, JPEG 2000 target PSNR (dB),
# JPEG quality (1-100)
DCM_JLS_ERROR_DEFAULT = 2
DCM_J2K_PSNR_DEFAULT = 60.0
DCM_JPEG_QUALITY_DEFAULT = 90
