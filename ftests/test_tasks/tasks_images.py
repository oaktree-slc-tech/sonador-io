'''	Tests of the imaging download tasks which need no server connection: the archive of a series
	is served by a stand-in imaging server, and the tests check what reaches the disk in each layout,
	the progress reported, what a cancelled or failed download leaves behind, and that neither a
	second archive for a folder, a transfer cut short nor an overlapping download loses data.

	Run from the directory containing the `sonador` package:
		python -m unittest sonador.ftests.test_tasks.tasks_images
'''
import os, tempfile, unittest, zipfile
from io import BytesIO
from unittest import mock

from sonador.servers import SonadorServer
from sonador.imaging.orthanc.base import ImagingSeries, ImagingDownloadCancelled, FILEARCHIVE_TYPE_ZIPARCHIVE, \
	FILEARCHIVE_TYPE_DICOMDIR
from sonador.tasks.images import download_imaging_filearchive

from ...test.fakes import IMAGESERVER_JSON, FakeResponse

__all__ = ['FileArchiveDownloadTestCase']

SERIES_PK = 'series-1'
ZIP_FILES = {
	'P1 Test/S1 Study/CT Series/CT000000.dcm': b'slice-0',
	'P1 Test/S1 Study/CT Series/CT000001.dcm': b'slice-1',
	'P1 Test/S1 Study/CT Series/CT000002.dcm': b'slice-2',
}
DICOMDIR_FILES = {'DICOMDIR': b'index', 'IMAGES/IM0': b'slice-0', 'IMAGES/IM1': b'slice-1'}


def archive_bytes(files):
	buffer = BytesIO()
	with zipfile.ZipFile(buffer, 'w') as archive:
		for name, data in files.items():
			archive.writestr(name, data)
	return buffer.getvalue()


class ArchiveResponse:
	'''	Stand-in for a streamed requests.Response which serves an archive in chunks
	'''
	def __init__(self, data, announce_size=False):
		self.data = data
		self.ok = True
		self.status_code = 200
		self.headers = {'Content-Length': str(len(data))} if announce_size else {}
		self.closed = False
		self.chunks_read = 0

	def iter_content(self, chunk_size=None):
		for start in range(0, len(self.data), chunk_size):
			self.chunks_read += 1
			yield self.data[start:start + chunk_size]

	def close(self):
		self.closed = True


class FileArchiveDownloadTestCase(unittest.TestCase):
	'''	`download_imaging_filearchive` writes the archive of a resource, or its contents, to disk
	'''
	def setUp(self):
		self.server = SonadorServer('https://sonador.invalid', apitoken='token', verify=True)
		self.iserver = self.server.imageserver_modelinstance_from_json(dict(IMAGESERVER_JSON))
		self.iserver._request_get = self._request_get
		self.series = ImagingSeries(self.iserver, {'ID': SERIES_PK, 'MainDicomTags': {}, 'Instances': []})
		self.archives = {'archive': archive_bytes(ZIP_FILES), 'media': archive_bytes(DICOMDIR_FILES)}
		self.announce_size = False
		self.requests = []
		self.responses = []
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.folder = tmp.name

	def _request_get(self, resource_endpoint, error_msg=None, headers=None, verify=None, **kwargs):
		kind = resource_endpoint.rsplit('/', 1)[-1]
		self.requests.append((kind, verify, kwargs))
		if kind == 'statistics':
			return FakeResponse({'DiskSize': '4096', 'CountInstances': 3}, url=resource_endpoint)
		response = ArchiveResponse(self.archives[kind], announce_size=self.announce_size)
		self.responses.append(response)
		return response

	def files(self):
		found = []
		for folder, _, names in os.walk(self.folder):
			found.extend(os.path.relpath(os.path.join(folder, name), self.folder).replace(os.sep, '/') for name in names)
		return sorted(found)

	def read(self, *path):
		with open(os.path.join(self.folder, *path), 'rb') as f:
			return f.read()

	def test_archive_is_saved_as_a_zip_file(self):
		path = download_imaging_filearchive(self.series, self.folder)

		self.assertEqual(path, os.path.join(self.folder, '%s.zip' % SERIES_PK))
		self.assertEqual(self.files(), ['%s.zip' % SERIES_PK])
		self.assertEqual(self.read('%s.zip' % SERIES_PK), self.archives['media'])
		self.assertEqual(self.requests, [('media', None, {'stream': True})])
		self.assertTrue(self.responses[0].closed)

	def test_extracted_archive_keeps_its_folders_under_the_resource_id(self):
		paths = download_imaging_filearchive(self.series, self.folder, extract=True)

		self.assertEqual(self.files(), ['%s/DICOMDIR' % SERIES_PK, '%s/IMAGES/IM0' % SERIES_PK, '%s/IMAGES/IM1' % SERIES_PK])
		self.assertEqual(sorted(os.path.relpath(p, self.folder).replace(os.sep, '/') for p in paths), self.files())
		self.assertEqual(self.read(SERIES_PK, 'IMAGES', 'IM1'), b'slice-1')

	def test_flat_extraction_writes_the_files_under_their_archive_names(self):
		paths = download_imaging_filearchive(self.series, self.folder, extract=True, flat=True,
			filearchive_type=FILEARCHIVE_TYPE_ZIPARCHIVE)

		self.assertEqual(self.files(), ['CT000000.dcm', 'CT000001.dcm', 'CT000002.dcm'])
		self.assertEqual([os.path.basename(p) for p in paths], ['CT000000.dcm', 'CT000001.dcm', 'CT000002.dcm'])
		self.assertEqual(self.read('CT000002.dcm'), b'slice-2')
		self.assertEqual(self.requests[0][0], 'archive')

	def test_flat_extraction_leaves_out_the_dicomdir_index(self):
		download_imaging_filearchive(self.series, self.folder, extract=True, flat=True,
			filearchive_type=FILEARCHIVE_TYPE_DICOMDIR)

		self.assertEqual(self.files(), ['IM0', 'IM1'])

	def test_flat_extraction_numbers_files_which_share_a_name(self):
		self.archives['archive'] = archive_bytes({'A/CT000000.dcm': b'a', 'B/CT000000.dcm': b'b', 'C/ct000000.dcm': b'c'})

		download_imaging_filearchive(self.series, self.folder, extract=True, flat=True,
			filearchive_type=FILEARCHIVE_TYPE_ZIPARCHIVE)

		self.assertEqual(self.files(), ['CT000000.dcm', 'CT000000_2.dcm', 'ct000000_3.dcm'])
		self.assertEqual((self.read('CT000000.dcm'), self.read('CT000000_2.dcm')), (b'a', b'b'))

	def test_flat_extraction_keeps_the_files_already_in_the_folder(self):
		first = download_imaging_filearchive(self.series, self.folder, extract=True, flat=True)
		self.archives['media'] = archive_bytes({'DICOMDIR': b'index', 'IMAGES/IM0': b'other-0'})
		second = download_imaging_filearchive(self.series, self.folder, extract=True, flat=True)

		self.assertEqual(self.files(), ['IM0', 'IM0_2', 'IM1'])
		self.assertEqual((self.read('IM0'), self.read('IM1'), self.read('IM0_2')), (b'slice-0', b'slice-1', b'other-0'))
		self.assertEqual([os.path.basename(p) for p in first], ['IM0', 'IM1'])
		self.assertEqual(second, [os.path.join(self.folder, 'IM0_2')])

	def test_flat_extraction_numbers_past_a_case_variant_in_the_folder(self):
		for name, data in (('im0', b'kept'), ('IM0_2', b'kept-2')):
			with open(os.path.join(self.folder, name), 'wb') as f:
				f.write(data)

		paths = download_imaging_filearchive(self.series, self.folder, extract=True, flat=True)

		self.assertEqual(paths, [os.path.join(self.folder, 'IM0_3'), os.path.join(self.folder, 'IM1')])
		self.assertEqual((self.read('im0'), self.read('IM0_2'), self.read('IM0_3')), (b'kept', b'kept-2', b'slice-0'))

	def test_flat_extraction_does_not_overwrite_a_file_created_after_the_folder_was_listed(self):
		listed = os.listdir

		def listdir(path):
			names = listed(path)
			with open(os.path.join(self.folder, 'IM0'), 'wb') as f:
				f.write(b'late')
			return names

		with mock.patch('os.listdir', listdir):
			paths = download_imaging_filearchive(self.series, self.folder, extract=True, flat=True)

		self.assertEqual([os.path.basename(p) for p in paths], ['IM0_2', 'IM1'])
		self.assertEqual((self.read('IM0'), self.read('IM0_2')), (b'late', b'slice-0'))

	def test_truncated_archive_is_refused_and_replaces_nothing(self):
		archive_path = os.path.join(self.folder, '%s.zip' % SERIES_PK)
		valid = self.archives['media']
		with open(archive_path, 'wb') as f:
			f.write(valid)
		self.archives['media'] = valid[:-22]

		with self.assertRaises(zipfile.BadZipFile):
			download_imaging_filearchive(self.series, self.folder)

		self.assertEqual(self.files(), ['%s.zip' % SERIES_PK])
		self.assertEqual(self.read('%s.zip' % SERIES_PK), valid)

	def test_truncated_archive_is_not_extracted(self):
		self.archives['media'] = self.archives['media'][:-22]

		for flat in (False, True):
			with self.assertRaises(zipfile.BadZipFile):
				download_imaging_filearchive(self.series, self.folder, extract=True, flat=flat)

		self.assertEqual(self.files(), [])

	def test_overlapping_downloads_of_a_resource_do_not_share_a_file(self):
		# Stored without compression and far larger than a write buffer, so the first chunk of
		# each transfer is on disk while the other transfer runs
		self.archives['media'] = archive_bytes({'DICOMDIR': b'index', 'IMAGES/IM0': os.urandom(512 * 1024)})
		chunk_size = 128 * 1024
		state = {'nested': None, 'polls': 0, 'files': None}

		def cancel_after_first_chunk():
			state['polls'] += 1
			return state['polls'] > 1

		def progress(received, expected):
			if state['nested'] is None:
				state['nested'] = False
				with self.assertRaises(ImagingDownloadCancelled):
					download_imaging_filearchive(self.series, self.folder, chunk_size=chunk_size,
						cancelled=cancel_after_first_chunk)
				state['nested'] = True
				state['files'] = self.files()

		path = download_imaging_filearchive(self.series, self.folder, chunk_size=chunk_size, progress=progress)

		self.assertTrue(state['nested'])
		# The cancelled call removed its own file and left the one of the running call
		self.assertEqual(len(state['files']), 1)
		self.assertEqual(self.files(), ['%s.zip' % SERIES_PK])
		self.assertEqual(self.read('%s.zip' % SERIES_PK), self.archives['media'])
		with zipfile.ZipFile(path) as archive:
			self.assertIsNone(archive.testzip())

	def test_flat_layout_requires_extraction(self):
		with self.assertRaises(ValueError):
			download_imaging_filearchive(self.series, self.folder, flat=True)
		self.assertEqual(self.requests, [])

	def test_missing_folder_is_refused(self):
		with self.assertRaises(ValueError):
			download_imaging_filearchive(self.series, os.path.join(self.folder, 'missing'))

	def test_progress_reports_the_bytes_received_and_the_announced_size(self):
		self.announce_size = True
		total = len(self.archives['archive'])
		seen = []

		download_imaging_filearchive(self.series, self.folder, extract=True, flat=True, chunk_size=64,
			filearchive_type=FILEARCHIVE_TYPE_ZIPARCHIVE, progress=lambda received, expected: seen.append((received, expected)))

		self.assertGreater(len(seen), 2)
		self.assertEqual(seen[0], (64, total))
		self.assertEqual(seen[-1], (total, total))
		self.assertEqual([received for received, _ in seen], sorted(received for received, _ in seen))

	def test_progress_has_no_expected_size_when_the_server_announces_none(self):
		seen = []
		download_imaging_filearchive(self.series, self.folder, progress=lambda received, expected: seen.append(expected))

		self.assertEqual(set(seen), {None})
		self.assertEqual([kind for kind, _, _ in self.requests], ['media'])

	def test_estimated_size_comes_from_the_resource_statistics(self):
		seen = []
		download_imaging_filearchive(self.series, self.folder, estimate_size=True, verify='test-ca.pem',
			progress=lambda received, expected: seen.append(expected))

		self.assertEqual(set(seen), {4096})
		self.assertEqual([(kind, verify) for kind, verify, _ in self.requests], [('statistics', 'test-ca.pem'), ('media', 'test-ca.pem')])

	def test_cancelling_stops_the_transfer_and_removes_the_partial_archive(self):
		polls = []

		def cancelled():
			polls.append(1)
			return len(polls) > 2

		with self.assertRaises(ImagingDownloadCancelled):
			download_imaging_filearchive(self.series, self.folder, chunk_size=64, cancelled=cancelled)

		self.assertEqual(self.files(), [])
		self.assertEqual(self.responses[0].chunks_read, 3)
		self.assertTrue(self.responses[0].closed)

	def test_cancelling_during_extraction_keeps_the_files_already_written(self):
		state = {'extracting': False, 'polls': 0}

		def progress(received, expected):
			state['extracting'] = received == len(self.archives['archive'])

		def cancelled():
			if state['extracting']:
				state['polls'] += 1
			return state['polls'] > 1

		with self.assertRaises(ImagingDownloadCancelled):
			download_imaging_filearchive(self.series, self.folder, extract=True, flat=True,
				filearchive_type=FILEARCHIVE_TYPE_ZIPARCHIVE, progress=progress, cancelled=cancelled)

		self.assertEqual(self.files(), ['CT000000.dcm'])

	def test_failed_transfer_leaves_nothing_behind(self):
		def failing(resource_endpoint, error_msg=None, headers=None, verify=None, **kwargs):
			raise IOError('connection lost')

		self.iserver._request_get = failing
		with self.assertRaises(IOError):
			download_imaging_filearchive(self.series, self.folder, extract=True)

		self.assertEqual(self.files(), [])

	def test_statistics_are_read_from_the_resource(self):
		self.assertEqual(self.series.statistics(), {'DiskSize': '4096', 'CountInstances': 3})
		self.assertEqual(self.requests, [('statistics', None, {})])
