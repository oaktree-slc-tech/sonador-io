'''	Offline tests of the pixel data helpers (`sonador.imaging.helpers.pixeldata`): the stored pixel
	representation chosen for a range of intensities, the selection of a compression and its encoder, the
	encoding of pixel data, the lossy compression history and the copy of private blocks. No server
	connection is needed; the compressed round trips use the RLE encoder that pydicom provides.

		python -m unittest sonador.ftests.test_dicom.dicom_pixeldata
'''
import io, unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pydicom
from pydicom.dataset import Dataset
from pydicom.uid import RLELossless, ExplicitVRLittleEndian, DeflatedExplicitVRLittleEndian, JPEGBaseline8Bit, \
	JPEGExtended12Bit, JPEG2000, JPEG2000Lossless, JPEGLSLossless, CTImageStorage, SecondaryCaptureImageStorage

from ... import apisettings
from ...apisettings.image import DCM_COMPRESSION_ALIASES, DCM_COMPRESSION_TRANSFER_SYNTAXES, DCM_MEDIA_STORAGE_CT_IMAGE, \
	DCM_SOP_CLASS_REQUIRED_HEADERS, DCM_RESCALE_OVERFLOW_RAISE, DCM_ENCODING_BACKEND_NATIVE
from ...imaging.helpers.conversion import array2dcmimg
from ...imaging.helpers.pixeldata import PixelRepresentation, dcm_tag_float, dcm_tag_int, dcm_tag_list, dcm_bits_needed, \
	dcm_stored_range, dcm_pixel_representation, dcm_stored_pixel_container, dcm_stored_pixel_values, \
	dcm_lossy_compression_history, dcm_compression_transfer_syntax, dcm_compression_backends, dcm_supported_compressions, \
	dcm_select_compression_backend, dcm_check_compression_sop_class, dcm_check_compression_representation, \
	dcm_encode_pixel_data, dcm_copy_private_blocks


__all__ = ['PixelTagValueTestCase', 'PixelRepresentationTestCase', 'PixelContainerTestCase', 'CompressionSelectionTestCase',
	'PixelDataEncodeTestCase', 'LossyHistoryTestCase', 'PrivateBlockCopyTestCase']


CT_TAGS = {'RescaleIntercept': '-1024', 'RescaleSlope': '1', 'PixelRepresentation': '0', 'BitsStored': '12'}


def reload(ds):
	buf = io.BytesIO()
	ds.save_as(buf)
	buf.seek(0)
	return pydicom.dcmread(buf)


class PixelTagValueTestCase(unittest.TestCase):
	def test_numbers(self):
		self.assertEqual(dcm_tag_float(' -1024 '), -1024.0)
		self.assertEqual(dcm_tag_int('12'), 12)
		for empty in (None, '', '  ', 'abc'):
			self.assertIsNone(dcm_tag_float(empty))
			self.assertIsNone(dcm_tag_int(empty))

	def test_lists(self):
		self.assertEqual(dcm_tag_list('ISO_10918_1\\ISO_15444_1'), ['ISO_10918_1', 'ISO_15444_1'])
		self.assertEqual(dcm_tag_list([1.5, 2]), ['1.5', '2'])
		self.assertEqual(dcm_tag_list(3), ['3'])
		self.assertEqual(dcm_tag_list(None), [])

	def test_ranges_and_bits(self):
		self.assertEqual(dcm_stored_range(12, True), (0, 4095))
		self.assertEqual(dcm_stored_range(16, False), (-32768, 32767))
		self.assertEqual(dcm_bits_needed(0, 4095, True), 12)
		self.assertEqual(dcm_bits_needed(0, 4096, True), 13)
		self.assertEqual(dcm_bits_needed(-1024, 3071, False), 13)


class PixelRepresentationTestCase(unittest.TestCase):
	def test_source_rescale_is_preserved(self):
		rep = dcm_pixel_representation(-1024, 3071, CT_TAGS)
		self.assertIsInstance(rep, PixelRepresentation)
		self.assertEqual((rep.intercept, rep.slope, rep.unsigned, rep.bits_stored, rep.preserved), (-1024.0, 1.0, True, 12, True))
		self.assertIs(rep.dtype, np.uint16)

	def test_source_rescale_is_widened_never_saturated(self):
		rep = dcm_pixel_representation(-1024, 5000, CT_TAGS)
		self.assertEqual((rep.unsigned, rep.bits_stored, rep.preserved), (True, 13, True))
		signed = dcm_pixel_representation(-2000, 3071, CT_TAGS)
		self.assertEqual((signed.unsigned, signed.preserved), (False, True))
		self.assertLessEqual(signed.stored_min, -976)

	def test_identity_rescale_without_source(self):
		rep = dcm_pixel_representation(-1000, 1000)
		self.assertEqual((rep.intercept, rep.slope, rep.unsigned, rep.bits_stored, rep.preserved), (0.0, 1.0, False, 16, False))
		self.assertEqual(dcm_pixel_representation(-1024, 3071, CT_TAGS, preserve_rescale=False).preserved, False)

	def test_negative_slope(self):
		rep = dcm_pixel_representation(0, 100, {'RescaleIntercept': '100', 'RescaleSlope': '-1', 'PixelRepresentation': '0', 'BitsStored': '8'})
		self.assertEqual((rep.slope, rep.unsigned, rep.preserved), (-1.0, True, True))
		np.testing.assert_array_equal(dcm_stored_pixel_values(np.array([0, 100]), rep), [100, 0])

	def test_overflow_adapts_or_raises(self):
		with self.assertLogs('sonador.imaging.helpers.pixeldata', level='WARNING'):
			rep = dcm_pixel_representation(-1024, 200000, CT_TAGS)
		self.assertEqual((rep.unsigned, rep.bits_stored, rep.preserved), (True, 16, False))
		self.assertGreater(rep.slope, 1.0)
		with self.assertRaisesRegex(ValueError, 'preserve'):
			dcm_pixel_representation(-1024, 200000, CT_TAGS, rescale_overflow=DCM_RESCALE_OVERFLOW_RAISE)
		with self.assertRaises(ValueError):
			dcm_pixel_representation(0, 200000, rescale_overflow=DCM_RESCALE_OVERFLOW_RAISE)
		with self.assertRaises(ValueError):
			dcm_pixel_representation(0, 1, rescale_overflow='clip')

	def test_stored_values_round_and_never_saturate(self):
		rep = dcm_pixel_representation(-1024, 3071, CT_TAGS)
		stored = dcm_stored_pixel_values(np.array([[-1024.0, 0.4], [0.6, 3071.0]]), rep)
		self.assertEqual(stored.dtype, np.uint16)
		np.testing.assert_array_equal(stored, [[0, 1024], [1025, 4095]])
		with self.assertRaises(ValueError):
			dcm_stored_pixel_values(np.array([5000.0]), rep)


class PixelContainerTestCase(unittest.TestCase):
	def test_narrow_representation_is_widened_to_8_bits(self):
		rep = dcm_stored_pixel_container(dcm_pixel_representation(0, 15, {'RescaleIntercept': '0', 'RescaleSlope': '1',
			'PixelRepresentation': '0', 'BitsStored': '4'}), SecondaryCaptureImageStorage)
		self.assertEqual((rep.bits_stored, rep.stored_max), (8, 255))
		self.assertIs(rep.dtype, np.uint8)

	def test_ct_requires_a_16_bit_container(self):
		narrow = dcm_pixel_representation(0, 200, {'RescaleIntercept': '0', 'RescaleSlope': '1', 'PixelRepresentation': '0', 'BitsStored': '8'})
		rep = dcm_stored_pixel_container(narrow, CTImageStorage)
		self.assertEqual(rep.bits_stored, 12)
		self.assertIs(rep.dtype, np.uint16)
		self.assertEqual(str(CTImageStorage), DCM_MEDIA_STORAGE_CT_IMAGE)

	def test_required_headers_of_secondary_capture(self):
		self.assertEqual(DCM_SOP_CLASS_REQUIRED_HEADERS[str(SecondaryCaptureImageStorage)], {'ConversionType': 'WSD'})


class CompressionSelectionTestCase(unittest.TestCase):
	def test_aliases_and_uids(self):
		self.assertIsNone(dcm_compression_transfer_syntax(None))
		self.assertIsNone(dcm_compression_transfer_syntax('none'))
		self.assertIsNone(dcm_compression_transfer_syntax(ExplicitVRLittleEndian))
		self.assertEqual(dcm_compression_transfer_syntax(' RLE '), RLELossless)
		self.assertEqual(dcm_compression_transfer_syntax(str(JPEG2000Lossless)), JPEG2000Lossless)
		self.assertEqual(dcm_compression_transfer_syntax('zlib'), DeflatedExplicitVRLittleEndian)
		for alias, syntax in DCM_COMPRESSION_ALIASES.items():
			self.assertTrue(syntax is None or syntax in DCM_COMPRESSION_TRANSFER_SYNTAXES, alias)
		for unsupported in ('lz4', '1.2.840.10008.1.2.4.100'):
			with self.assertRaises(ValueError):
				dcm_compression_transfer_syntax(unsupported)

	def test_backends(self):
		self.assertEqual(dcm_compression_backends(None), [DCM_ENCODING_BACKEND_NATIVE])
		self.assertEqual(dcm_compression_backends(DeflatedExplicitVRLittleEndian), [DCM_ENCODING_BACKEND_NATIVE])
		self.assertIn('pydicom:pydicom', dcm_compression_backends(RLELossless))
		support = dcm_supported_compressions()
		self.assertEqual(list(support), [None] + list(DCM_COMPRESSION_TRANSFER_SYNTAXES))
		self.assertEqual(dcm_select_compression_backend(RLELossless, 'pydicom'), 'pydicom:pydicom')
		with self.assertRaises(ValueError):
			dcm_select_compression_backend(RLELossless, 'no-such-plugin')

	def test_imagecodecs_encoder_must_take_the_sample_precision(self):
		from ...imaging.helpers import pixeldata

		def encoder(data, level=None, bitspersample=None, out=None): pass
		def narrow_encoder(data, level=None, out=None): pass
		codec = SimpleNamespace(available=True)
		for function, offered in ((encoder, True), (narrow_encoder, False)):
			module = SimpleNamespace(JPEGLS=codec, jpegls_encode=function)
			with mock.patch.object(pixeldata, '_imagecodecs', return_value=module):
				self.assertEqual(pixeldata._imagecodecs_available('jpegls'), offered)
				self.assertEqual('imagecodecs' in dcm_compression_backends(JPEGLSLossless), offered)
		with mock.patch.object(pixeldata, '_imagecodecs', return_value=None):
			self.assertFalse(pixeldata._imagecodecs_available('jpegls'))

	def test_sop_class_and_representation_checks(self):
		dcm_check_compression_sop_class(RLELossless, CTImageStorage)
		dcm_check_compression_sop_class(JPEGBaseline8Bit, SecondaryCaptureImageStorage)
		with self.assertRaisesRegex(ValueError, 'BitsAllocated'):
			dcm_check_compression_sop_class(JPEGBaseline8Bit, CTImageStorage)

		rep = dcm_pixel_representation(0, 1000, {'RescaleIntercept': '0', 'RescaleSlope': '1', 'PixelRepresentation': '0', 'BitsStored': '10'})
		self.assertIs(dcm_check_compression_representation(RLELossless, rep), rep)
		self.assertEqual(dcm_check_compression_representation(JPEGExtended12Bit, rep).bits_stored, 12)
		with self.assertRaisesRegex(ValueError, 'unsigned'):
			dcm_check_compression_representation(JPEGExtended12Bit, dcm_pixel_representation(-5, 5))
		with self.assertRaises(ValueError):
			dcm_check_compression_representation(JPEGBaseline8Bit, rep)


class PixelDataEncodeTestCase(unittest.TestCase):
	def setUp(self):
		self.arr = (np.arange(35 * 20, dtype=np.uint16).reshape((20, 35)) % 4096).astype(np.uint16)

	def dataset(self):
		ds = array2dcmimg(self.arr, dcm_attrs={'SOPClassUID': SecondaryCaptureImageStorage}, dcm_implicit_vr=False)
		ds.BitsStored, ds.HighBit = 12, 11
		return ds

	def test_uncompressed_is_left_alone(self):
		ds = self.dataset()
		self.assertEqual(dcm_encode_pixel_data(ds, self.arr), self.arr.nbytes)
		self.assertEqual(ds.file_meta.TransferSyntaxUID, ExplicitVRLittleEndian)

	def test_rle_round_trip_keeps_the_instance_uid(self):
		ds = self.dataset()
		uid = ds.SOPInstanceUID
		size = dcm_encode_pixel_data(ds, self.arr, RLELossless, 'pydicom')
		self.assertEqual(size, len(ds.PixelData))
		self.assertEqual(ds.SOPInstanceUID, uid)
		reloaded = reload(ds)
		self.assertEqual(reloaded.file_meta.TransferSyntaxUID, RLELossless)
		np.testing.assert_array_equal(reloaded.pixel_array, self.arr)

	def test_deflate_is_applied_when_saved(self):
		ds = self.dataset()
		self.assertEqual(dcm_encode_pixel_data(ds, self.arr, DeflatedExplicitVRLittleEndian), self.arr.nbytes)
		reloaded = reload(ds)
		self.assertEqual(reloaded.file_meta.TransferSyntaxUID, DeflatedExplicitVRLittleEndian)
		np.testing.assert_array_equal(reloaded.pixel_array, self.arr)

	def test_array2dcmimg_takes_an_encoding_plugin(self):
		arr = (np.arange(35 * 21).reshape((21, 35)) % 256).astype(np.uint8)
		ds = array2dcmimg(arr, dcm_attrs={'SOPClassUID': SecondaryCaptureImageStorage}, dcm_compression=RLELossless,
			dcm_encoding_plugin='pydicom')
		reloaded = reload(ds)
		self.assertEqual(reloaded.file_meta.TransferSyntaxUID, RLELossless)
		np.testing.assert_array_equal(reloaded.pixel_array, arr)
		with self.assertRaises(Exception):
			array2dcmimg(arr, dcm_attrs={'SOPClassUID': SecondaryCaptureImageStorage}, dcm_compression=RLELossless,
				dcm_encoding_plugin='no-such-plugin')

	def test_array2dcmimg_accepted_compressions(self):
		arr = (np.arange(16 * 12).reshape((12, 16)) * 17 % 4096).astype(np.uint16)
		attrs = {'SOPClassUID': SecondaryCaptureImageStorage}

		# RLE is the only transfer syntax accepted unless the caller widens the list
		with self.assertRaisesRegex(ValueError, 'Unsupported compression type'):
			array2dcmimg(arr, dcm_attrs=dict(attrs), dcm_compression=JPEG2000Lossless)
		with self.assertRaisesRegex(ValueError, 'Unsupported compression type'):
			array2dcmimg(arr, dcm_attrs=dict(attrs), dcm_compression=JPEG2000Lossless, dcm_compression_supported=(RLELossless,))

		# With no list the transfer syntax goes to pydicom: encoded when an encoder is installed, refused by
		# pydicom otherwise, and never by the list
		calls = []
		with mock.patch('pydicom.dataset.Dataset.compress', autospec=True,
				side_effect=lambda ds, syntax, arr=None, **kwargs: calls.append((syntax, kwargs))):
			array2dcmimg(arr, dcm_attrs=dict(attrs), dcm_compression=JPEG2000Lossless, dcm_compression_supported=None,
				dcm_encoding_plugin='pylibjpeg')
		self.assertEqual(calls, [(JPEG2000Lossless, {'encoding_plugin': 'pylibjpeg'})])

		ds = array2dcmimg(arr, dcm_attrs=dict(attrs), dcm_compression=RLELossless, dcm_compression_supported=None)
		np.testing.assert_array_equal(reload(ds).pixel_array, arr)


class LossyHistoryTestCase(unittest.TestCase):
	def test_lossless_source_and_encoding(self):
		self.assertEqual(dcm_lossy_compression_history(), {'LossyImageCompression': '00'})
		self.assertEqual(dcm_lossy_compression_history({}, RLELossless, 2.0), {'LossyImageCompression': '00'})

	def test_lossy_encoding_is_recorded(self):
		self.assertEqual(dcm_lossy_compression_history({}, JPEG2000, 8.126), {'LossyImageCompression': '01',
			'LossyImageCompressionRatio': [8.13], 'LossyImageCompressionMethod': ['ISO_15444_1']})

	def test_history_of_the_source_is_carried_forward(self):
		src = {'LossyImageCompression': '01', 'LossyImageCompressionRatio': '10', 'LossyImageCompressionMethod': 'ISO_10918_1'}
		self.assertEqual(dcm_lossy_compression_history(src, RLELossless), {'LossyImageCompression': '01',
			'LossyImageCompressionRatio': [10.0], 'LossyImageCompressionMethod': ['ISO_10918_1']})
		self.assertEqual(dcm_lossy_compression_history(src, JPEG2000, 4)['LossyImageCompressionMethod'], ['ISO_10918_1', 'ISO_15444_1'])


class PrivateBlockCopyTestCase(unittest.TestCase):
	def test_named_creators_are_copied_to_a_free_block(self):
		src = Dataset()
		block = src.private_block(0x0011, 'ACME PLANNING 1.0', create=True)
		block.add_new(0x01, 'LO', 'left')
		block.add_new(0x02, 'DS', '1.5')
		other = src.private_block(0x0011, 'OTHER VENDOR', create=True)
		other.add_new(0x01, 'LO', 'not copied')

		dst = Dataset()
		dst.private_block(0x0011, 'ALREADY THERE', create=True).add_new(0x01, 'LO', 'kept')

		self.assertEqual(dcm_copy_private_blocks(src, dst, ['ACME PLANNING 1.0']), 2)
		copied = dst.private_block(0x0011, 'ACME PLANNING 1.0')
		self.assertEqual(copied[0x01].value, 'left')
		self.assertEqual(float(copied[0x02].value), 1.5)
		self.assertEqual(dst.private_block(0x0011, 'ALREADY THERE')[0x01].value, 'kept')
		with self.assertRaises(KeyError):
			dst.private_block(0x0011, 'OTHER VENDOR')
		self.assertEqual(dcm_copy_private_blocks(src, Dataset(), None), 0)

	def test_constants_are_exported_by_the_settings_package(self):
		self.assertIs(apisettings.DCM_COMPRESSION_ALIASES, DCM_COMPRESSION_ALIASES)
		self.assertEqual(apisettings.DCMHEADER_RESCALE_INTERCEPT, 'RescaleIntercept')
