import os, io, posixpath, logging, contextlib, datetime, zipfile, requests
from collections import namedtuple
from time import sleep, time

import pydicom
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import generate_uid, ExplicitVRLittleEndian, SecondaryCaptureImageStorage

from client import apisettings as gapi
from client.utils.general import create_token

from ..apisettings import IMAGING_SERVER_RESOURCE_PATIENT, IMAGING_SERVER_RESOURCE_STUDY, \
	IMAGING_SERVER_RESOURCE_SERIES, IMAGING_SERVER_RESOURCE_IMAGE, IMAGING_SERVER_LAST_UPDATE, \
	IMAGING_SERVER_PARENT_PATIENT, IMAGING_SERVER_PARENT_STUDY, IMAGING_SERVER_MAINDICOM, IMAGING_SERVER_STABLE, \
	DCMHEADER_PATIENT_ID, DCMHEADER_STUDY_INSTANCE_UID, DCMHEADER_SERIES_INSTANCE_UID, DICOMWEB_ENDPOINT_ARCHIVE

from ..imaging.orthanc import ImagingStudy, ImagingSeries
from ..tasks.uploads import imageserver_upload_archive

from ..test.acl import AclBaseTestCase, TESTGROUP01, TESTUSER01

logger = logging.getLogger(__name__)


# DICOM UID which is guaranteed to have no DicomIdentifiers mapping
DCMWEB_UNKNOWN_UID = '9.9.9.9.9.9.9.9'

# Path segment of the DICOMweb index endpoints (orthanc-sonador#66)
DICOMWEB_ENDPOINT_INDEX = 'index'

# Optional test settings.
#	SONADOR_TEST_ORTHANC_DATABASE_URL: SQLAlchemy URL of the Orthanc database. Rows the plugin API
#		does not expose (instance parent_id, a main cache row's own private-tag values) are read
#		from the database, and stale values are staged there. Assertions which need it are
#		skipped when it is not set.
#	SONADOR_TEST_DCM_PRIVATE_CREATOR: private creator of the server's configured private main
#		DICOM tags, needed to write those tags into the staged instances. The private-tag cases
#		are skipped when it is not set.
ENV_TEST_DATABASE_URL = 'SONADOR_TEST_ORTHANC_DATABASE_URL'
ENV_TEST_PRIVATE_CREATOR = 'SONADOR_TEST_DCM_PRIVATE_CREATOR'

# Seconds to wait for a staged study to become stable and for the change handlers to settle
STABLE_TIMEOUT = 90
STABLE_SETTLE = 3

CACHE_QUERY_ENDPOINTS = {
	IMAGING_SERVER_RESOURCE_PATIENT: '/cache/patients',
	IMAGING_SERVER_RESOURCE_STUDY: '/cache/studies',
	IMAGING_SERVER_RESOURCE_SERIES: '/cache/series',
}

CACHE_INDEX_ENDPOINTS = {
	IMAGING_SERVER_RESOURCE_PATIENT: 'patients',
	IMAGING_SERVER_RESOURCE_STUDY: 'studies',
	IMAGING_SERVER_RESOURCE_SERIES: 'series',
	IMAGING_SERVER_RESOURCE_IMAGE: 'instances',
}

CACHE_TABLES = {
	IMAGING_SERVER_RESOURCE_PATIENT: 'sonador_cache_patient',
	IMAGING_SERVER_RESOURCE_STUDY: 'sonador_cache_study',
	IMAGING_SERVER_RESOURCE_SERIES: 'sonador_cache_series',
	IMAGING_SERVER_RESOURCE_IMAGE: 'sonador_cache_instance',
}


StagedSeries = namedtuple('StagedSeries', ('series_uid', 'pk', 'instances'))
StagedStudy = namedtuple('StagedStudy', ('marker', 'study_uid', 'pk', 'patient_pk', 'series', 'private_values'))
PrivateTag = namedtuple('PrivateTag', ('name', 'group', 'element', 'vr'))


def private_tag_value(tag, token):
	'''	A value for a private tag of the provided VR which identifies the test run
	'''
	return str(abs(hash(token)) % 100000) if tag.vr in ('IS', 'DS') else 'index-test %s %s' % (tag.name, token)


class SonadorDcmIndexEndpointTestCase(AclBaseTestCase):
	'''	Test the DICOMweb index endpoints (orthanc-sonador#66 5.7):

			POST {dicomweb_root}/studies/{StudyInstanceUID}/index
			POST {dicomweb_root}/series/{SeriesInstanceUID}/index

		The series endpoint re-indexes the patient, the study and the series in one transaction.
		The study endpoint re-indexes the patient and the study, then each of the study's series
		in a transaction of its own.

		Each test stages a synthetic study (generated here, so that it has several series and
		instances), waits for the change handlers to finish with it, damages the cache through
		the internal /cache/{type}/{orthanc-id}/index endpoints, and repairs it. The staged
		study is removed from Orthanc on exit.
	'''

	def tearDown(self):
		'''	Remove server policies associated with test data
		'''
		self.tearDownAcl()

	# -------------------------------------------------------------------------------------------
	# URLs and requests

	def public_apiurl(self, iserver, resource_endpoint):
		'''	Fully qualified Orthanc API URL on the public origin (see tests_manage.py)
		'''
		return iserver.orthanc_apiurl(resource_endpoint, internal_dns=False)

	def dcmweb_index_url(self, iserver, resource_class, uid):
		'''	DICOMweb index URL: {dicomweb_root}/{studies|series}/{uid}/index
		'''
		return self.public_apiurl(iserver, posixpath.join(
			iserver.dicomweb_root, resource_class.fetch_endpoint, uid, DICOMWEB_ENDPOINT_INDEX))

	def orthanc_request(self, iserver, method, endpoint, **kwargs):
		return requests.request(method, self.public_apiurl(iserver, endpoint),
			headers=iserver.orthanc_request_headers(), verify=iserver.verify_ssl(), timeout=300, **kwargs)

	def dcmweb_index(self, iserver, resource_class, uid, method='POST'):
		return requests.request(method, self.dcmweb_index_url(iserver, resource_class, uid),
			headers=iserver.orthanc_request_headers(), verify=iserver.verify_ssl(), timeout=300)

	def internal_index(self, iserver, method, resource_type, pk, body=None):
		'''	Internal index endpoint: {POST|DELETE} /cache/{type}/{orthanc-id}/index
		'''
		return self.orthanc_request(iserver, method,
			posixpath.join('/cache', CACHE_INDEX_ENDPOINTS[resource_type], pk, DICOMWEB_ENDPOINT_INDEX),
			json=body)

	def assertStatus(self, r, status_code, msg=None):
		self.assertEqual(r.status_code, status_code, msg='%s Expected %s. Got: %s. Body: %s' % (
			msg or 'Unexpected status code.', status_code, r.status_code, r.text[:1500]))

	# -------------------------------------------------------------------------------------------
	# Cache reads

	def cache_rows(self, iserver, resource_type, query):
		'''	Cache rows matching the query, read through the plugin's cache query endpoints
		'''
		r = self.orthanc_request(iserver, 'POST', CACHE_QUERY_ENDPOINTS[resource_type], json={ 'Query': query })
		self.assertStatus(r, 200, msg='Cache query failed for %s %s.' % (resource_type, query))
		return r.json()

	def cache_row(self, iserver, resource_type, query):
		'''	The single cache row matching the query, or None
		'''
		rows = self.cache_rows(iserver, resource_type, query)
		self.assertTrue(len(rows) <= 1, msg='More than one %s cache row matches %s' % (resource_type, query))
		return rows[0] if rows else None

	def cache_state(self, iserver, staged):
		'''	Cache rows of the staged study: patient, study and one row (or None) per series
		'''
		return {
			IMAGING_SERVER_RESOURCE_PATIENT: self.cache_row(iserver, IMAGING_SERVER_RESOURCE_PATIENT,
				{ DCMHEADER_PATIENT_ID: staged.marker }),
			IMAGING_SERVER_RESOURCE_STUDY: self.cache_row(iserver, IMAGING_SERVER_RESOURCE_STUDY,
				{ DCMHEADER_STUDY_INSTANCE_UID: staged.study_uid }),
			IMAGING_SERVER_RESOURCE_SERIES: [self.cache_row(iserver, IMAGING_SERVER_RESOURCE_SERIES,
				{ DCMHEADER_SERIES_INSTANCE_UID: sx.series_uid }) for sx in staged.series],
		}

	def assertCacheLinked(self, iserver, staged, series=None):
		'''	Assert that the patient, the study and the provided series (default: all) have cache
			rows linked through parent_id
		'''
		state = self.cache_state(iserver, staged)
		self.assertIsNotNone(state[IMAGING_SERVER_RESOURCE_PATIENT], msg='Patient cache row is missing')
		self.assertIsNotNone(state[IMAGING_SERVER_RESOURCE_STUDY], msg='Study cache row is missing')
		self.assertEqual(state[IMAGING_SERVER_RESOURCE_STUDY].get(IMAGING_SERVER_PARENT_PATIENT), staged.patient_pk,
			msg='Study cache row is not linked to its patient')

		for sx, row in zip(staged.series, state[IMAGING_SERVER_RESOURCE_SERIES]):
			if series is not None and sx.pk not in series:
				continue
			self.assertIsNotNone(row, msg='Series cache row %s is missing' % sx.pk)
			self.assertEqual(row.get(IMAGING_SERVER_PARENT_STUDY), staged.pk,
				msg='Series cache row %s is not linked to its study' % sx.pk)

		return state

	def assertCacheAbsent(self, iserver, staged):
		state = self.cache_state(iserver, staged)
		self.assertIsNone(state[IMAGING_SERVER_RESOURCE_PATIENT], msg='Patient cache row is still present')
		self.assertIsNone(state[IMAGING_SERVER_RESOURCE_STUDY], msg='Study cache row is still present')
		self.assertTrue(all(row is None for row in state[IMAGING_SERVER_RESOURCE_SERIES]),
			msg='A series cache row is still present')

	def assertOperations(self, r, expected):
		'''	Assert that the response lists the expected operations, as (Type, ID) pairs, in order,
			and that each succeeded
		'''
		body = r.json()
		operations = body.get(gapi.OPERATIONS) or []
		self.assertEqual([(op.get('Type'), op.get('ID')) for op in operations], expected,
			msg='Operations do not match. Body: %s' % body)
		self.assertTrue(all(op.get(gapi.STATUS) == gapi.SUCCESS for op in operations),
			msg='Not every operation succeeded. Body: %s' % body)
		self.assertEqual(body.get(gapi.STATUS), gapi.SUCCESS, msg='Top-level status is not success. Body: %s' % body)

	# -------------------------------------------------------------------------------------------
	# Database access (optional)

	def db(self):
		'''	SQLAlchemy engine for the Orthanc database. Skips the test when it is not configured.
		'''
		url = os.environ.get(ENV_TEST_DATABASE_URL)
		if not url:
			self.skipTest('%s is not set; this case reads cache rows the plugin API does not expose.' % ENV_TEST_DATABASE_URL)

		if not getattr(self, '_db_engine', None):
			from sqlalchemy import create_engine
			self._db_engine = create_engine(url)
		return self._db_engine

	def db_query(self, sql, **params):
		from sqlalchemy import text
		with self.db().connect() as conn:
			return [dict(row._mapping) for row in conn.execute(text(sql), params)]

	def db_execute(self, sql, **params):
		from sqlalchemy import text
		with self.db().begin() as conn:
			conn.execute(text(sql), params)

	def db_row_count(self, resource_type, uids):
		return self.db_query('SELECT count(*) AS n FROM %s WHERE uid = ANY(:uids)' % CACHE_TABLES[resource_type],
			uids=list(uids))[0]['n']

	def db_main_and_private(self, resource_type, pk):
		'''	Main cache row's orthanc data and the level's private-tag row data
		'''
		table = CACHE_TABLES[resource_type]
		main = self.db_query('SELECT orthanc FROM %s WHERE uid = :uid' % table, uid=pk)
		private = self.db_query('SELECT orthanc FROM %s_private WHERE uid = :uid' % table, uid=pk)
		return (main[0]['orthanc'] if main else None), (private[0]['orthanc'] if private else None)

	# -------------------------------------------------------------------------------------------
	# Configured private tags

	def configured_private_tags(self, iserver):
		'''	Private main DICOM tags configured for each level, from /cache/dcm-tags
		'''
		r = self.orthanc_request(iserver, 'GET', '/cache/dcm-tags')
		self.assertStatus(r, 200, msg='Unable to read the configured DICOM tags.')

		tags = {}
		for level, ltags in r.json().items():
			for code, tagdef in (ltags or {}).items():
				if tagdef.get('private'):
					group, element = (int(c, 16) for c in (tagdef.get('code') or code).split(','))
					tags.setdefault(level, []).append(
						PrivateTag(tagdef.get('tag'), group, element, (tagdef.get('vr') or {}).get('code')))
		return tags

	def require_private_tags(self, iserver):
		'''	Private creator and configured private tags for the study and series levels.
			Skips the test when either is unavailable.
		'''
		creator = os.environ.get(ENV_TEST_PRIVATE_CREATOR)
		if not creator:
			self.skipTest('%s is not set; private tags cannot be written into the staged instances.'
				% ENV_TEST_PRIVATE_CREATOR)

		tags = self.configured_private_tags(iserver)
		if not tags.get(IMAGING_SERVER_RESOURCE_STUDY) or not tags.get(IMAGING_SERVER_RESOURCE_SERIES):
			self.skipTest('The server has no private main DICOM tags configured for the study and series levels.')

		return creator, tags

	# -------------------------------------------------------------------------------------------
	# Staging

	def build_archive(self, marker, n_series, n_instances, private=None):
		'''	Zip archive of a synthetic study: one patient, one study, n_series series of
			n_instances instances each.

			@input private (tuple): (creator, {level: [PrivateTag]}, {series index: token}).
				Every instance carries the study-level tags; the instances of series i carry the
				series-level tags with values derived from token i. The patient-level tags are
				left out.

			@returns tuple: zipfile.ZipFile, study UID, list of series UIDs, private values
				written ({level or series UID: {tag name: value}})
		'''
		buf = io.BytesIO()
		study_uid = generate_uid()
		series_uids = [generate_uid() for _ in range(n_series)]
		private_values = {}

		if private:
			creator, tags, tokens = private
			private_values[IMAGING_SERVER_RESOURCE_STUDY] = { t.name: private_tag_value(t, marker)
				for t in tags.get(IMAGING_SERVER_RESOURCE_STUDY, []) }
			for i, series_uid in enumerate(series_uids):
				private_values[series_uid] = { t.name: private_tag_value(t, tokens.get(i, marker))
					for t in tags.get(IMAGING_SERVER_RESOURCE_SERIES, []) }

		with zipfile.ZipFile(buf, 'w') as zf:
			for sxi, series_uid in enumerate(series_uids):
				for ii in range(n_instances):
					ds = Dataset()
					ds.file_meta = FileMetaDataset()
					ds.file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
					ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
					ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
					ds.SOPClassUID = SecondaryCaptureImageStorage
					ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID
					ds.PatientID = marker
					ds.PatientName = 'Index^Test'
					ds.StudyInstanceUID = study_uid
					ds.SeriesInstanceUID = series_uid
					ds.StudyDate = datetime.date.today().strftime('%Y%m%d')
					ds.StudyTime = '120000'
					ds.StudyDescription = 'Index test %s' % marker
					ds.SeriesDescription = 'Index test series %d' % (sxi + 1)
					ds.Modality = 'OT'
					ds.SeriesNumber = sxi + 1
					ds.InstanceNumber = ii + 1
					ds.Rows = ds.Columns = 8
					ds.SamplesPerPixel = 1
					ds.PhotometricInterpretation = 'MONOCHROME2'
					ds.BitsAllocated = ds.BitsStored = 8
					ds.HighBit = 7
					ds.PixelRepresentation = 0
					ds.PixelData = bytes(64)

					if private:
						for level, values in ((IMAGING_SERVER_RESOURCE_STUDY, private_values[IMAGING_SERVER_RESOURCE_STUDY]),
								(IMAGING_SERVER_RESOURCE_SERIES, private_values[series_uid])):
							for t in tags.get(level, []):
								block = ds.private_block(t.group, creator, create=True)
								block.add_new(t.element & 0xff, t.vr, values[t.name])

					fbuf = io.BytesIO()
					pydicom.dcmwrite(fbuf, ds, enforce_file_format=True)
					zf.writestr('series%d/instance%d.dcm' % (sxi, ii), fbuf.getvalue())

		buf.seek(0)
		return zipfile.ZipFile(buf), study_uid, series_uids, private_values

	def wait_stable(self, iserver, study_pk):
		'''	Wait for the staged study to become stable, then for the change handlers to finish
		'''
		deadline = time() + STABLE_TIMEOUT
		while time() < deadline:
			r = self.orthanc_request(iserver, 'GET', posixpath.join('/studies', study_pk))
			if r.ok and r.json().get(IMAGING_SERVER_STABLE):
				sleep(STABLE_SETTLE)
				return
			sleep(1)

		self.fail('Staged study %s did not become stable within %ss' % (study_pk, STABLE_TIMEOUT))

	@contextlib.contextmanager
	def stageStudy(self, iserver, n_series=2, n_instances=3, private=None):
		'''	Context manager: upload a synthetic study, wait for it to settle, and remove it from
			Orthanc on exit. Yields a StagedStudy.
		'''
		marker = 'INDEX-TEST-%s' % create_token()[:12]
		archive, study_uid, series_uids, private_values = self.build_archive(
			marker, n_series, n_instances, private=private)

		patient_pk = None
		try:
			imageserver_upload_archive(iserver, archive)

			r = self.orthanc_request(iserver, 'POST', '/tools/find', json={
				'Level': IMAGING_SERVER_RESOURCE_STUDY, 'Query': { DCMHEADER_STUDY_INSTANCE_UID: study_uid }, 'Expand': True })
			self.assertStatus(r, 200, msg='Unable to find the staged study.')
			self.assertEqual(len(r.json()), 1, msg='Expected one staged study. Got: %s' % r.text[:500])
			study = r.json()[0]
			patient_pk = study.get(IMAGING_SERVER_PARENT_PATIENT)

			series = []
			for series_uid in series_uids:
				r = self.orthanc_request(iserver, 'POST', '/tools/find', json={
					'Level': IMAGING_SERVER_RESOURCE_SERIES, 'Query': { DCMHEADER_SERIES_INSTANCE_UID: series_uid }, 'Expand': True })
				self.assertStatus(r, 200, msg='Unable to find a staged series.')
				sx = r.json()[0]
				self.assertEqual(len(sx.get('Instances') or []), n_instances,
					msg='Staged series %s does not hold %d instances' % (series_uid, n_instances))
				series.append(StagedSeries(series_uid, sx.get('ID'), list(sx.get('Instances'))))

			self.wait_stable(iserver, study.get('ID'))
			yield StagedStudy(marker, study_uid, study.get('ID'), patient_pk, series, private_values)

		finally:
			if patient_pk:
				r = self.orthanc_request(iserver, 'DELETE', posixpath.join('/patients', patient_pk))
				if not r.ok:
					logger.warning('Unable to remove staged patient %s: %s %s' % (patient_pk, r.status_code, r.text[:200]))

	def remove_patient_from_cache(self, iserver, staged):
		'''	Remove the staged patient from the cache. The database cascade removes its study,
			series and instance rows; remove_cache_resource removes the private-tag rows.
		'''
		r = self.internal_index(iserver, 'DELETE', IMAGING_SERVER_RESOURCE_PATIENT, staged.patient_pk)
		self.assertStatus(r, 200, msg='Unable to remove the staged patient from the cache.')
		self.assertCacheAbsent(iserver, staged)

	def stage_unlinked_instances(self, iserver, staged, sx):
		'''	Recreate the state a failed upload leaves (orthanc-sonador#66 2.8): no series cache row,
			and instance rows with no parent
		'''
		r = self.internal_index(iserver, 'DELETE', IMAGING_SERVER_RESOURCE_SERIES, sx.pk)
		self.assertStatus(r, 200, msg='Unable to remove the series from the cache.')
		self.assertIsNone(self.cache_row(iserver, IMAGING_SERVER_RESOURCE_SERIES, { DCMHEADER_SERIES_INSTANCE_UID: sx.series_uid }),
			msg='Series cache row survived its removal')

		for pk in sx.instances:
			r = self.internal_index(iserver, 'POST', IMAGING_SERVER_RESOURCE_IMAGE, pk, body={ 'link': False })
			self.assertStatus(r, 200, msg='Unable to index instance %s unlinked.' % pk)

		if os.environ.get(ENV_TEST_DATABASE_URL):
			rows = self.db_query('SELECT uid, parent_id FROM sonador_cache_instance WHERE uid = ANY(:uids)', uids=sx.instances)
			self.assertEqual(sorted(r['uid'] for r in rows), sorted(sx.instances), msg='Instance rows were not written')
			self.assertTrue(all(r['parent_id'] is None for r in rows), msg='Instance rows were written linked')

	def assertInstancesLinked(self, sx):
		'''	Assert that the series' instance rows point at the series. Needs the database.
		'''
		if not os.environ.get(ENV_TEST_DATABASE_URL):
			logger.warning('%s is not set; instance linkage of series %s not checked' % (ENV_TEST_DATABASE_URL, sx.pk))
			return

		rows = self.db_query('SELECT uid, parent_id FROM sonador_cache_instance WHERE uid = ANY(:uids)', uids=sx.instances)
		self.assertEqual(sorted(r['uid'] for r in rows), sorted(sx.instances), msg='Instance rows are missing')
		self.assertTrue(all(r['parent_id'] == sx.pk for r in rows),
			msg='Instance rows do not point at series %s: %s' % (sx.pk, rows))

	def assertPrivateTagsCurrent(self, resource_type, pk, expected):
		'''	Assert that the private-tag row and the main row's orthanc data both hold the expected
			private-tag values. Needs the database.
		'''
		main, private = self.db_main_and_private(resource_type, pk)
		self.assertIsNotNone(main, msg='%s %s has no cache row' % (resource_type, pk))
		self.assertIsNotNone(private, msg='%s %s has no private-tag row' % (resource_type, pk))

		for name, value in expected.items():
			self.assertEqual(str(private.get(name)), str(value),
				msg='%s %s private-tag row: %s=%r, expected %r' % (resource_type, pk, name, private.get(name), value))
			self.assertEqual(str(main.get(name)), str(value),
				msg='%s %s main row: %s=%r, expected %r' % (resource_type, pk, name, main.get(name), value))

	# -------------------------------------------------------------------------------------------
	# Tests

	def test_dcmweb_index_series_admin(self, *args, **kwargs):
		'''	Series endpoint as a superuser: 200, re-indexes the patient, the study, then the series
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver) as staged:
			sx = staged.series[0]
			r = self.dcmweb_index(iserver, ImagingSeries, sx.series_uid)
			self.assertStatus(r, 200)
			self.assertOperations(r, [
				(IMAGING_SERVER_RESOURCE_PATIENT, staged.patient_pk),
				(IMAGING_SERVER_RESOURCE_STUDY, staged.pk),
				(IMAGING_SERVER_RESOURCE_SERIES, sx.pk),
			])
			self.assertEqual((r.json().get('Type'), r.json().get('ID')), (IMAGING_SERVER_RESOURCE_SERIES, sx.pk),
				msg='Response does not identify the requested series')

	def test_dcmweb_index_study_admin(self, *args, **kwargs):
		'''	Study endpoint as a superuser: 200, re-indexes the patient, the study, then every series
			Orthanc reports for the study
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=3) as staged:
			r = self.orthanc_request(iserver, 'GET', posixpath.join('/studies', staged.pk))
			orthanc_series = r.json().get(IMAGING_SERVER_RESOURCE_SERIES)

			r = self.dcmweb_index(iserver, ImagingStudy, staged.study_uid)
			self.assertStatus(r, 200)
			self.assertOperations(r,
				[(IMAGING_SERVER_RESOURCE_PATIENT, staged.patient_pk), (IMAGING_SERVER_RESOURCE_STUDY, staged.pk)]
				+ [(IMAGING_SERVER_RESOURCE_SERIES, pk) for pk in orthanc_series])
			self.assertEqual(sorted(orthanc_series), sorted(sx.pk for sx in staged.series),
				msg='Orthanc reports a different series list for the staged study')

	def test_dcmweb_index_study_repairs_empty_cache(self, *args, **kwargs):
		'''	With the patient, study and series rows all absent, the study endpoint restores them,
			linked through parent_id
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=2) as staged:
			self.remove_patient_from_cache(iserver, staged)

			r = self.dcmweb_index(iserver, ImagingStudy, staged.study_uid)
			self.assertStatus(r, 200)
			self.assertCacheLinked(iserver, staged)

	def test_dcmweb_index_series_repairs_missing_ancestors(self, *args, **kwargs):
		'''	With the patient, study and series rows all absent, the series endpoint restores the
			patient, the study and that series
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=2) as staged:
			self.remove_patient_from_cache(iserver, staged)
			sx = staged.series[0]

			r = self.dcmweb_index(iserver, ImagingSeries, sx.series_uid)
			self.assertStatus(r, 200)
			state = self.assertCacheLinked(iserver, staged, series=(sx.pk,))
			self.assertIsNone(state[IMAGING_SERVER_RESOURCE_SERIES][1],
				msg='The series endpoint indexed a series other than the requested one')

	def test_dcmweb_index_series_with_unlinked_instances(self, *args, **kwargs):
		'''	A series with no cache row whose instances have unlinked cache rows is indexed by the
			internal series endpoint and by the DICOMweb series endpoint, and its instance rows
			point at it afterwards (orthanc-sonador#66 2.8, FR-5)
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=2, n_instances=3) as staged:
			sx = staged.series[0]

			# Internal endpoint
			self.stage_unlinked_instances(iserver, staged, sx)
			r = self.internal_index(iserver, 'POST', IMAGING_SERVER_RESOURCE_SERIES, sx.pk)
			self.assertStatus(r, 200, msg='Internal series index failed with unlinked instance rows present.')
			self.assertCacheLinked(iserver, staged, series=(sx.pk,))
			self.assertInstancesLinked(sx)

			# DICOMweb endpoint
			self.stage_unlinked_instances(iserver, staged, sx)
			r = self.dcmweb_index(iserver, ImagingSeries, sx.series_uid)
			self.assertStatus(r, 200, msg='DICOMweb series index failed with unlinked instance rows present.')
			self.assertCacheLinked(iserver, staged, series=(sx.pk,))
			self.assertInstancesLinked(sx)

			# Study endpoint
			self.stage_unlinked_instances(iserver, staged, sx)
			r = self.dcmweb_index(iserver, ImagingStudy, staged.study_uid)
			self.assertStatus(r, 200, msg='DICOMweb study index failed with unlinked instance rows present.')
			self.assertCacheLinked(iserver, staged)
			self.assertInstancesLinked(sx)

	def test_dcmweb_index_mtime(self, *args, **kwargs):
		'''	Only the requested resource's mtime advances (FR-18)
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=2) as staged:
			mtime = lambda row: row.get(IMAGING_SERVER_LAST_UPDATE)

			# Study endpoint: the study advances; the patient and the series keep theirs
			before = self.assertCacheLinked(iserver, staged)
			sleep(1.5)
			self.assertStatus(self.dcmweb_index(iserver, ImagingStudy, staged.study_uid), 200)
			after = self.assertCacheLinked(iserver, staged)

			self.assertNotEqual(mtime(after[IMAGING_SERVER_RESOURCE_STUDY]), mtime(before[IMAGING_SERVER_RESOURCE_STUDY]),
				msg='Study mtime did not advance on the study endpoint')
			self.assertEqual(mtime(after[IMAGING_SERVER_RESOURCE_PATIENT]), mtime(before[IMAGING_SERVER_RESOURCE_PATIENT]),
				msg='Patient mtime changed on the study endpoint')
			for b, a in zip(before[IMAGING_SERVER_RESOURCE_SERIES], after[IMAGING_SERVER_RESOURCE_SERIES]):
				self.assertEqual(mtime(a), mtime(b), msg='Series %s mtime changed on the study endpoint' % a.get('ID'))

			# Series endpoint: the series advances; the patient and the study keep theirs
			before = after
			sleep(1.5)
			sx = staged.series[0]
			self.assertStatus(self.dcmweb_index(iserver, ImagingSeries, sx.series_uid), 200)
			after = self.assertCacheLinked(iserver, staged)

			self.assertNotEqual(mtime(after[IMAGING_SERVER_RESOURCE_SERIES][0]), mtime(before[IMAGING_SERVER_RESOURCE_SERIES][0]),
				msg='Series mtime did not advance on the series endpoint')
			self.assertEqual(mtime(after[IMAGING_SERVER_RESOURCE_SERIES][1]), mtime(before[IMAGING_SERVER_RESOURCE_SERIES][1]),
				msg='Sibling series mtime changed on the series endpoint')
			self.assertEqual(mtime(after[IMAGING_SERVER_RESOURCE_PATIENT]), mtime(before[IMAGING_SERVER_RESOURCE_PATIENT]),
				msg='Patient mtime changed on the series endpoint')
			self.assertEqual(mtime(after[IMAGING_SERVER_RESOURCE_STUDY]), mtime(before[IMAGING_SERVER_RESOURCE_STUDY]),
				msg='Study mtime changed on the series endpoint')

	def test_dcmweb_index_repeatable(self, *args, **kwargs):
		'''	Repeating the study endpoint answers 200 and changes no row counts
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=2) as staged:
			count = lambda state: (
				int(state[IMAGING_SERVER_RESOURCE_PATIENT] is not None), int(state[IMAGING_SERVER_RESOURCE_STUDY] is not None),
				sum(1 for row in state[IMAGING_SERVER_RESOURCE_SERIES] if row is not None))

			self.assertStatus(self.dcmweb_index(iserver, ImagingStudy, staged.study_uid), 200)
			first = count(self.cache_state(iserver, staged))
			self.assertStatus(self.dcmweb_index(iserver, ImagingStudy, staged.study_uid), 200)
			second = count(self.cache_state(iserver, staged))

			self.assertEqual(first, (1, 1, len(staged.series)), msg='Unexpected row counts after the first request')
			self.assertEqual(second, first, msg='Row counts changed on the second request')

			if os.environ.get(ENV_TEST_DATABASE_URL):
				instances = [pk for sx in staged.series for pk in sx.instances]
				self.assertEqual(self.db_row_count(IMAGING_SERVER_RESOURCE_IMAGE, instances), len(instances),
					msg='Instance row count changed')

	def test_dcmweb_index_private_tags_missing(self, *args, **kwargs):
		'''	With the private-tag rows removed, one study request leaves the private-tag row and the
			main row's orthanc data holding the instance's values, for the study and each series
			(FR-19)
		'''
		iserver = self.getImageServer(*args, **kwargs)
		creator, tags = self.require_private_tags(iserver)
		self.db()

		with self.stageStudy(iserver, n_series=2, private=(creator, tags, { 0: 'a', 1: 'b' })) as staged:
			self.remove_patient_from_cache(iserver, staged)
			self.assertEqual(self.db_query('SELECT count(*) AS n FROM sonador_cache_study_private WHERE uid = :uid',
				uid=staged.pk)[0]['n'], 0, msg='Study private-tag row survived the cache removal')

			self.assertStatus(self.dcmweb_index(iserver, ImagingStudy, staged.study_uid), 200)

			self.assertPrivateTagsCurrent(IMAGING_SERVER_RESOURCE_STUDY, staged.pk,
				staged.private_values[IMAGING_SERVER_RESOURCE_STUDY])
			for sx in staged.series:
				self.assertPrivateTagsCurrent(IMAGING_SERVER_RESOURCE_SERIES, sx.pk, staged.private_values[sx.series_uid])

	def test_dcmweb_index_private_tags_stale(self, *args, **kwargs):
		'''	With a configured private tag set to a wrong value in both the private-tag row and the
			main row, one request restores the instance's values: the study endpoint for the study
			and one series, then the series endpoint for a second series (FR-19)
		'''
		iserver = self.getImageServer(*args, **kwargs)
		creator, tags = self.require_private_tags(iserver)
		self.db()

		with self.stageStudy(iserver, n_series=2, private=(creator, tags, { 0: 'a', 1: 'b' })) as staged:
			study_tag = tags[IMAGING_SERVER_RESOURCE_STUDY][0].name
			series_tag = tags[IMAGING_SERVER_RESOURCE_SERIES][0].name

			def make_stale(resource_type, pk, tag):
				table = CACHE_TABLES[resource_type]
				for t in (table, table + '_private'):
					self.db_execute("UPDATE %s SET orthanc = jsonb_set(orthanc::jsonb, ARRAY[:tag]::text[], to_jsonb('stale'::text)) "
						'WHERE uid = :uid' % t, tag=tag, uid=pk)
				main, private = self.db_main_and_private(resource_type, pk)
				self.assertEqual((main.get(tag), private.get(tag)), ('stale', 'stale'), msg='Stale value was not staged')

			# Study endpoint: study and first series
			make_stale(IMAGING_SERVER_RESOURCE_STUDY, staged.pk, study_tag)
			make_stale(IMAGING_SERVER_RESOURCE_SERIES, staged.series[0].pk, series_tag)
			self.assertStatus(self.dcmweb_index(iserver, ImagingStudy, staged.study_uid), 200)
			self.assertPrivateTagsCurrent(IMAGING_SERVER_RESOURCE_STUDY, staged.pk,
				staged.private_values[IMAGING_SERVER_RESOURCE_STUDY])
			self.assertPrivateTagsCurrent(IMAGING_SERVER_RESOURCE_SERIES, staged.series[0].pk,
				staged.private_values[staged.series[0].series_uid])

			# Series endpoint: second series
			sx = staged.series[1]
			make_stale(IMAGING_SERVER_RESOURCE_SERIES, sx.pk, series_tag)
			self.assertStatus(self.dcmweb_index(iserver, ImagingSeries, sx.series_uid), 200)
			self.assertPrivateTagsCurrent(IMAGING_SERVER_RESOURCE_SERIES, sx.pk, staged.private_values[sx.series_uid])

	def test_dcmweb_index_denied_non_admin(self, *args, **kwargs):
		'''	A user whose group holds a wildcard policy granting view, modify, remove and acl
			receives 403 on both endpoints
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)
		iserver.admin_create_acl(testgroup01, {
			'resource': '*', 'duration': 1, 'query': True, 'upload': True, 'view': True, 'modify': True,
			'remove': True, 'comment_edit': True, 'comment_view': True, 'acl': True,
		})

		with self.stageStudy(iserver, n_series=1) as staged:
			with self.getLimitedImageServer(iserver, testuser01, object_data={'description': 'Index endpoint testing'}) as iserver_test:

				# The grant is real: the user can read the study
				r = self.orthanc_request(iserver_test, 'GET', posixpath.join('/studies', staged.pk))
				self.assertStatus(r, 200, msg='Wildcard policy does not grant the test user access to the study.')

				self.assertStatus(self.dcmweb_index(iserver_test, ImagingStudy, staged.study_uid), 403,
					msg='Non-superuser was not denied on the study index endpoint.')
				self.assertStatus(self.dcmweb_index(iserver_test, ImagingSeries, staged.series[0].series_uid), 403,
					msg='Non-superuser was not denied on the series index endpoint.')

	def test_dcmweb_index_unknown_uid(self, *args, **kwargs):
		'''	An unknown UID answers 404 with a JSON Error body
		'''
		iserver = self.getImageServer(*args, **kwargs)

		for resource_class in (ImagingStudy, ImagingSeries):
			r = self.dcmweb_index(iserver, resource_class, DCMWEB_UNKNOWN_UID)
			self.assertStatus(r, 404, msg='Unknown UID on %s.' % resource_class.fetch_endpoint)
			self.assertTrue(r.json().get(gapi.ERROR), msg='404 body carries no error: %s' % r.text[:200])
			self.assertEqual(r.json().get(gapi.STATUS), gapi.FAIL, msg='404 body status: %s' % r.text[:200])

	def test_dcmweb_index_method_not_allowed(self, *args, **kwargs):
		'''	GET, PUT and DELETE on the index endpoints answer 405, and a rejected DELETE removes nothing.

			HEAD, PATCH and OPTIONS are not asserted. Orthanc's HTTP server answers them before any
			plugin callback runs (HEAD 404, PATCH 400, OPTIONS 404), on every route, and the nginx
			ingress answers the CORS preflight before proxy_pass. See orthanc-sonador#57 V-2 and
			test_dcmweb_manage_method_not_allowed.
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=1) as staged:
			for resource_class, uid in ((ImagingStudy, staged.study_uid), (ImagingSeries, staged.series[0].series_uid)):
				for method in ('GET', 'PUT', 'DELETE'):
					self.assertStatus(self.dcmweb_index(iserver, resource_class, uid, method=method), 405,
						msg='%s on %s index.' % (method, resource_class.fetch_endpoint))

			self.assertCacheLinked(iserver, staged)

	def test_cache_index_internal_unchanged(self, *args, **kwargs):
		'''	POST /cache/studies/{orthanc-id}/index answers the single-resource body and indexes only
			the study
		'''
		iserver = self.getImageServer(*args, **kwargs)

		with self.stageStudy(iserver, n_series=2) as staged:
			before = self.assertCacheLinked(iserver, staged)
			sleep(1.5)

			r = self.internal_index(iserver, 'POST', IMAGING_SERVER_RESOURCE_STUDY, staged.pk)
			self.assertStatus(r, 200)
			self.assertEqual(r.json(), {
				gapi.OPCODE: 'index-study', 'Type': IMAGING_SERVER_RESOURCE_STUDY, 'ID': staged.pk, gapi.STATUS: gapi.SUCCESS,
			}, msg='Internal index response changed')

			after = self.assertCacheLinked(iserver, staged)
			self.assertNotEqual(after[IMAGING_SERVER_RESOURCE_STUDY].get(IMAGING_SERVER_LAST_UPDATE),
				before[IMAGING_SERVER_RESOURCE_STUDY].get(IMAGING_SERVER_LAST_UPDATE), msg='Study was not re-indexed')
			self.assertEqual(after[IMAGING_SERVER_RESOURCE_PATIENT].get(IMAGING_SERVER_LAST_UPDATE),
				before[IMAGING_SERVER_RESOURCE_PATIENT].get(IMAGING_SERVER_LAST_UPDATE), msg='Patient was re-indexed')
			for b, a in zip(before[IMAGING_SERVER_RESOURCE_SERIES], after[IMAGING_SERVER_RESOURCE_SERIES]):
				self.assertEqual(a.get(IMAGING_SERVER_LAST_UPDATE), b.get(IMAGING_SERVER_LAST_UPDATE),
					msg='Series %s was re-indexed' % a.get('ID'))

	def test_dcmweb_download_unknown_uid(self, *args, **kwargs):
		'''	GET .../archive for an unknown UID answers a JSON 404
		'''
		iserver = self.getImageServer(*args, **kwargs)

		for resource_class in (ImagingStudy, ImagingSeries):
			r = requests.get(self.public_apiurl(iserver, posixpath.join(
					iserver.dicomweb_root, resource_class.fetch_endpoint, DCMWEB_UNKNOWN_UID, DICOMWEB_ENDPOINT_ARCHIVE)),
				headers=iserver.orthanc_request_headers(), verify=iserver.verify_ssl(), timeout=30, allow_redirects=False)
			self.assertStatus(r, 404, msg='Unknown UID on %s archive.' % resource_class.fetch_endpoint)
			self.assertTrue(r.json().get(gapi.ERROR), msg='404 body carries no error: %s' % r.text[:200])
