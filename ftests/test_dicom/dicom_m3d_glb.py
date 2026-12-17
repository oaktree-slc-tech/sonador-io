'''	Offline tests of the export of a GLB scene as a new M3D series (`sonador.tasks.m3dglb`): the
	attributes taken from the parent series, the links, the units and frame, the encapsulated payload,
	and the upload of the instance with its retry.

	Run from the directory containing the `sonador` package:
		python -m unittest sonador.ftests.test_dicom.dicom_m3d_glb
'''
import struct, json, unittest

import requests
from io import BytesIO
from types import SimpleNamespace

from pydicom import dcmread

from ...apisettings import DCMHEADER_SOURCE_INSTANCE_SEQUENCE, DCMHEADER_SR_REF_SERIES_SEQ, DCMHEADER_SR_REF_INSTANCE_SEQ, \
	DCMHEADER_FRAME_OF_REFERENCE_UID, DCMHEADER_STUDY_INSTANCE_UID, DCMHEADER_PERFORMED_PROCEDURE_STEP_DESCRIPTION, \
	DCMHEADER_MODALITY, DCM_SOURCE_FORM_SERIES
from ...apisettings.media import DCMEDIA_ENCAPSULATED_OBJ_SOP_CLASS, DCMEDIA_GLB_MIMETYPE, DCMEDIA_GLB_MODALITY
from ...apisettings.m3d import M3D_UNIT_M
from ...imaging.helpers.m3d import dcm_m3d_units
from ...imaging.helpers.headers import dcm_source_references
from client.errors import ClientOperationError

from ...tasks.m3dglb import M3DGlbExportOperation, M3DGlbExportContent, M3D_GLB_PARENT_TAGS, M3D_GLB_CHARACTER_SET
from ...servers.base import OrthancServerBase


__all__ = ('M3DGlbExportOperationTest',)


STUDY, OTHER_STUDY, FRAME = '1.2.826.0.1.3680043.8.498.10', '1.2.826.0.1.3680043.8.498.11', '1.2.826.0.1.3680043.8.498.12'
SX_PARENT, SX_LINK, SX_FOREIGN = '1.2.826.0.1.3680043.8.498.20', '1.2.826.0.1.3680043.8.498.21', '1.2.826.0.1.3680043.8.498.22'


def glb(label):
	'''	Minimal binary glTF whose JSON chunk names the label, so that each payload differs
	'''
	body = json.dumps({'asset': {'version': '2.0'}, 'scenes': [{'name': label}], 'scene': 0}).encode()
	body += b' ' * (-len(body) % 4)
	chunk = struct.pack('<II', len(body), 0x4E4F534A) + body
	return struct.pack('<III', 0x46546C67, 2, 12 + len(chunk)) + chunk


def parent_tags(**extra):
	tags = {'PatientID': 'P-1', 'PatientName': 'Test^Export', 'PatientSex': 'O', 'StudyInstanceUID': STUDY,
		'StudyID': 'S1', 'AccessionNumber': 'A1', 'StudyDescription': 'Export test', 'StudyDate': '20260101',
		'StudyTime': '120000', 'ClinicalTrialSponsorName': 'Sponsor', 'ClinicalTrialProtocolID': 'PR-1',
		'ClinicalTrialSiteID': 'SITE-1', 'ClinicalTrialSiteName': 'Site', 'ClinicalTrialSubjectID': 'SUBJ-1',
		'ClinicalTrialCoordinatingCenterName': 'Centre', 'Modality': 'M3D', 'SeriesDescription': 'Models',
		'SeriesInstanceUID': SX_PARENT, 'SOPClassUID': '1.2.840.10008.5.1.4.1.1.104.3', 'SOPInstanceUID': SX_PARENT + '.1',
		DCMHEADER_FRAME_OF_REFERENCE_UID: FRAME}
	tags.update(extra)
	return tags


class FakePacs:
	'''	Server that records the bytes of each upload and, while `fail` is set, raises the client's error.
		With `store_then_fail`, it keeps the instance and then raises, as a lost reply does.
	'''
	def __init__(self, fail=False):
		self.files, self.payloads, self.fail, self.store_then_fail = [], [], fail, False

	def upload_image(self, stream, **kwargs):
		data = stream.read()
		ds = dcmread(BytesIO(data))
		if self.fail and not self.store_then_fail:
			raise ClientOperationError('upload of "%s" refused' % ds.ContentDescription)
		self.files.append(ds)
		self.payloads.append(data)
		if self.store_then_fail:
			raise ClientOperationError('reply to the upload of "%s" lost' % ds.ContentDescription)
		return SimpleNamespace(ok=True)


class M3DGlbExportOperationTest(unittest.TestCase):

	def series(self, series_uid, study_uid=STUDY, tags=None, pacs=None):
		instance = SimpleNamespace(sop_class_uid='1.2.840.10008.5.1.4.1.1.104.3', sop_instance_uid=series_uid + '.1',
			tags=tags or parent_tags(SeriesInstanceUID=series_uid, StudyInstanceUID=study_uid))
		return SimpleNamespace(series_uid=series_uid, pk=series_uid, instances_collection=[instance], pacs=pacs,
			parent=SimpleNamespace(study_uid=study_uid))

	def setUp(self):
		self.pacs = FakePacs()
		self.parent = self.series(SX_PARENT, pacs=self.pacs)
		self.link = self.series(SX_LINK)

	def export(self, label='walk', **kwargs):
		options = dict(series_description='Motion', series_number=301, links=[self.link],
			frame_of_reference_uid=FRAME, manufacturer='Sonador', model_name='Sonador IO for Blender',
			software_versions=['sonadorio_blender 0.2.0', 'Blender 5.3.0'])
		options.update(kwargs)
		return M3DGlbExportOperation(self.parent, M3DGlbExportContent(glb(label), label), **options)

	def read(self, export):
		return dcmread(export.serialize())

	def test_instance(self):
		'''	Identifiers, class, MIME type, modality, units, frame and equipment of an instance
		'''
		export = self.export(notes='Authored in Blender')
		ds = self.read(export)
		self.assertEqual(ds.file_meta.MediaStorageSOPClassUID, ds.SOPClassUID)
		self.assertEqual(ds.file_meta.MediaStorageSOPInstanceUID, ds.SOPInstanceUID)
		self.assertEqual((ds.SOPClassUID, ds.MIMETypeOfEncapsulatedDocument, ds.Modality),
			(DCMEDIA_ENCAPSULATED_OBJ_SOP_CLASS, DCMEDIA_GLB_MIMETYPE, DCMEDIA_GLB_MODALITY))
		self.assertEqual(ds.SOPInstanceUID, export.content.sop_instance_uid)
		self.assertEqual((ds.SeriesInstanceUID, ds.SeriesDescription, ds.SeriesNumber, ds.InstanceNumber, ds.ContentDescription),
			(export.series_uid, 'Motion', 301, 1, 'walk'))
		self.assertNotEqual(ds.SeriesInstanceUID, SX_PARENT)
		self.assertEqual(dcm_m3d_units(ds), M3D_UNIT_M)
		self.assertEqual(ds.FrameOfReferenceUID, FRAME)
		self.assertEqual(ds.PerformedProcedureStepDescription, 'Authored in Blender')
		self.assertEqual((ds.Manufacturer, ds.ManufacturerModelName, list(ds.SoftwareVersions)),
			('Sonador', 'Sonador IO for Blender', ['sonadorio_blender 0.2.0', 'Blender 5.3.0']))
		for tag in ('SeriesDate', 'SeriesTime', 'ContentDate', 'ContentTime'):
			self.assertTrue(str(getattr(ds, tag)), tag)

	def test_parent_attributes(self):
		'''	Patient, study and clinical trial attributes are the parent's; its series attributes are not copied
		'''
		ds = self.read(self.export())
		tags = parent_tags()
		for tag in M3D_GLB_PARENT_TAGS:
			if tag in tags:
				self.assertEqual(str(getattr(ds, tag)), tags[tag], tag)
		self.assertEqual(ds.StudyInstanceUID, STUDY)

	def test_modality_from_parent_headers(self):
		'''	An instance built from headers that carry another modality has the modality M3D
		'''
		parent = self.series(SX_PARENT, tags=parent_tags(Modality='CT'))
		export = M3DGlbExportOperation(parent, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301,
			parent_tags=M3D_GLB_PARENT_TAGS | {DCMHEADER_MODALITY})
		self.assertEqual(self.read(export).Modality, DCMEDIA_GLB_MODALITY)

	def test_links(self):
		'''	One Source Instance Sequence item in the series form and one Referenced Series Sequence item with
			the Series Instance UID only for each link, the parent first
		'''
		export = self.export(links=[self.link, SX_PARENT, self.link])
		ds = self.read(export)
		self.assertEqual(export.link_uids, [SX_PARENT, SX_LINK])
		self.assertEqual([str(item.SeriesInstanceUID) for item in ds.SourceInstanceSequence], [SX_PARENT, SX_LINK])
		self.assertTrue(all('ReferencedSOPInstanceUID' not in item and 'StudyInstanceUID' not in item
			for item in ds.SourceInstanceSequence))
		self.assertEqual([str(item.SeriesInstanceUID) for item in ds.ReferencedSeriesSequence], [SX_PARENT, SX_LINK])
		self.assertTrue(all(DCMHEADER_SR_REF_INSTANCE_SEQ not in item for item in ds.ReferencedSeriesSequence))
		self.assertEqual([(ref.series_uid, ref.form) for ref in dcm_source_references(ds)],
			[(SX_PARENT, DCM_SOURCE_FORM_SERIES), (SX_LINK, DCM_SOURCE_FORM_SERIES)])

	def test_no_frame(self):
		export = self.export(frame_of_reference_uid=None, notes=' ')
		ds = self.read(export)
		self.assertNotIn(DCMHEADER_FRAME_OF_REFERENCE_UID, ds)
		self.assertNotIn('PositionReferenceIndicator', ds)
		self.assertNotIn(DCMHEADER_PERFORMED_PROCEDURE_STEP_DESCRIPTION, ds)

	def test_payload(self):
		'''	The encapsulated document is byte for byte the GLB
		'''
		export = self.export()
		ds = self.read(export)
		self.assertEqual(ds.EncapsulatedDocument, export.content.glb)
		self.assertEqual(ds.EncapsulatedDocumentLength, len(export.content.glb))

	def test_one_series_one_instance(self):
		'''	A new Series Instance UID and SOP Instance UID; Instance Number 1; UIDs given are used
		'''
		export = self.export()
		ds = self.read(export)
		self.assertEqual((ds.SeriesInstanceUID, ds.SOPInstanceUID, ds.InstanceNumber),
			(export.series_uid, export.content.sop_instance_uid, 1))
		given = M3DGlbExportOperation(self.parent, M3DGlbExportContent(glb('walk'), 'walk', sop_instance_uid='1.2.826.0.1.3680043.8.498.30'),
			'Motion', 301, series_uid='1.2.826.0.1.3680043.8.498.31')
		ds = self.read(given)
		self.assertEqual((ds.SeriesInstanceUID, ds.SOPInstanceUID), ('1.2.826.0.1.3680043.8.498.31', '1.2.826.0.1.3680043.8.498.30'))

	def test_encoding_is_repeatable(self):
		'''	Identifiers and timestamps are fixed when the export is created
		'''
		export = self.export()
		self.assertEqual(export.serialize().read(), export.serialize().read())

	def test_refusals(self):
		for kwargs in ({'series_description': ' '}, {'series_number': None}, {'series_number': ''},
				{'links': [self.series(SX_FOREIGN, study_uid=OTHER_STUDY)]}):
			with self.assertRaises(ValueError, msg=kwargs):
				self.export(**kwargs)
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(None, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301)
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(self.parent, None, 'Motion', 301)
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(self.parent, [M3DGlbExportContent(glb('a'), 'a'), M3DGlbExportContent(glb('b'), 'b')], 'Motion', 301)
		with self.assertRaises(ValueError):
			M3DGlbExportContent(b'', 'empty')
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(SX_PARENT, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301,
				parent_headers=parent_tags(StudyInstanceUID=''))

		# Without a study in the headers, the study of the parent resource is used
		export = M3DGlbExportOperation(self.series(SX_PARENT, tags=parent_tags(StudyInstanceUID='')),
			M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301)
		self.assertEqual(export.study_uid, STUDY)

	def test_upload(self):
		'''	`upload` returns the reply of the server; every call sends the same instance
		'''
		export = self.export()
		self.assertTrue(export.upload().ok)
		self.assertEqual([str(ds.ContentDescription) for ds in self.pacs.files], ['walk'])
		self.assertEqual(self.pacs.files[0].EncapsulatedDocument, export.content.glb)
		export.upload()
		self.assertEqual(self.pacs.payloads[0], self.pacs.payloads[1])

	def test_failed_upload_raises_and_retry(self):
		'''	A refused upload raises the client's error and stores nothing; a second call sends the same instance,
			with its SOP Instance UID
		'''
		self.pacs.fail = True
		export = self.export()
		with self.assertRaises(ClientOperationError):
			export.upload()
		self.assertEqual(self.pacs.files, [])

		self.pacs.fail = False
		self.assertTrue(export.upload().ok)
		self.assertEqual(str(self.pacs.files[0].SOPInstanceUID), export.content.sop_instance_uid)

	def test_lost_reply_and_retry(self):
		'''	When the server stores the instance and the reply is lost, `upload` raises; the retry sends identical
			bytes with the same Series and SOP Instance UIDs
		'''
		self.pacs.fail = self.pacs.store_then_fail = True
		export = self.export()
		with self.assertRaises(ClientOperationError):
			export.upload()
		self.pacs.fail = self.pacs.store_then_fail = False
		export.upload()
		self.assertEqual(len(self.pacs.payloads), 2)
		self.assertEqual(self.pacs.payloads[0], self.pacs.payloads[1])
		self.assertEqual([(str(ds.SeriesInstanceUID), str(ds.SOPInstanceUID)) for ds in self.pacs.files],
			[(export.series_uid, export.content.sop_instance_uid)] * 2)

	def test_upload_needs_a_server(self):
		export = M3DGlbExportOperation(self.series(SX_PARENT), M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301)
		with self.assertRaises(ValueError):
			export.upload()
		self.assertTrue(export.upload(pacs=self.pacs).ok)

	def test_parent_headers_given(self):
		'''	Headers given as a pydicom dataset replace those of the parent's first instance
		'''
		ds_parent = dcmread(self.export().serialize())
		ds_parent.SeriesInstanceUID = SX_PARENT
		ds_parent.PatientID = 'P-2'
		export = M3DGlbExportOperation(SX_PARENT, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301,
			parent_headers=ds_parent)
		self.assertEqual((export.patient_id, export.study_uid, export.link_uids), ('P-2', STUDY, [SX_PARENT]))
		self.assertEqual(self.read(export).PatientID, 'P-2')

	# Character set

	def test_unicode_text(self):
		'''	Text of the parent and of the export outside ASCII is written in UTF-8 and read back unchanged
		'''
		parent = self.series(SX_PARENT, tags=parent_tags(SpecificCharacterSet='ISO_IR 192', PatientName='山田^太郎',
			StudyDescription='股関節'))
		export = M3DGlbExportOperation(parent, M3DGlbExportContent(glb('歩行'), '歩行'), '歩行', 301, notes='注記')
		ds = dcmread(BytesIO(export.serialize().read()))
		self.assertEqual(ds.SpecificCharacterSet, M3D_GLB_CHARACTER_SET)
		self.assertEqual((str(ds.PatientName), ds.StudyDescription, ds.SeriesDescription, ds.ContentDescription,
			ds.PerformedProcedureStepDescription), ('山田^太郎', '股関節', '歩行', '歩行', '注記'))

	def test_unicode_export_text_only(self):
		'''	An ASCII parent with a description outside ASCII is written in UTF-8
		'''
		export = self.export(label='Gang', series_description='Gehen – Ablauf', notes='Ü')
		ds = dcmread(BytesIO(export.serialize().read()))
		self.assertEqual(ds.SpecificCharacterSet, M3D_GLB_CHARACTER_SET)
		self.assertEqual((ds.SeriesDescription, ds.PerformedProcedureStepDescription, ds.PatientName),
			('Gehen – Ablauf', 'Ü', 'Test^Export'))

	# Identity

	def test_content_is_immutable_and_rebuilds_its_export(self):
		'''	The content cannot be changed; an operation built again from it for the same series encodes the same
			instance
		'''
		content = M3DGlbExportContent(glb('walk'), 'walk', sop_instance_uid='1.2.826.0.1.3680043.8.498.40')
		with self.assertRaises(AttributeError):
			content.glb = b'other'
		first = M3DGlbExportOperation(self.parent, content, 'Motion', 301, series_uid='1.2.826.0.1.3680043.8.498.41')
		again = M3DGlbExportOperation(self.parent, content, 'Motion', 301, series_uid='1.2.826.0.1.3680043.8.498.41')
		self.assertEqual((self.read(first).SeriesInstanceUID, self.read(first).SOPInstanceUID),
			('1.2.826.0.1.3680043.8.498.41', '1.2.826.0.1.3680043.8.498.40'))
		self.assertEqual(self.read(first).EncapsulatedDocument, self.read(again).EncapsulatedDocument)
		self.assertEqual(self.read(first).SOPInstanceUID, self.read(again).SOPInstanceUID)

	def test_content_needs_a_glb(self):
		for glb_value in (b'', None, 'not bytes'):
			with self.assertRaises(ValueError):
				M3DGlbExportContent(glb_value, 'walk')
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(self.parent, glb('walk'), 'Motion', 301)

	def test_parent_headers_of_another_series(self):
		'''	Headers of another series, study or patient than the parent resource are refused
		'''
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(self.parent, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301,
				parent_headers=parent_tags(SeriesInstanceUID=SX_LINK, PatientID='P-2'))
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(self.parent, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301,
				parent_headers=parent_tags(StudyInstanceUID=OTHER_STUDY))
		parent = self.series(SX_PARENT)
		parent.parent.patientid = 'P-2'
		with self.assertRaises(ValueError):
			M3DGlbExportOperation(parent, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301)

		# Headers that do not state the series, and a parent given by its UID only, are accepted
		headers = parent_tags()
		del headers['SeriesInstanceUID']
		export = M3DGlbExportOperation(self.parent, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301, parent_headers=headers)
		self.assertEqual(export.study_uid, STUDY)
		export = M3DGlbExportOperation(SX_PARENT, M3DGlbExportContent(glb('walk'), 'walk'), 'Motion', 301, parent_headers=parent_tags())
		self.assertEqual(export.link_uids, [SX_PARENT])

	def test_new_series_uid_is_new(self):
		'''	A Series Instance UID given for the new series may not be that of the parent or a link
		'''
		for uid in (SX_PARENT, SX_LINK):
			with self.assertRaises(ValueError, msg=uid):
				self.export(series_uid=uid)

	def test_links_checked_before_duplicates_dropped(self):
		'''	A link of another study is refused even when a link of the same UID came first; duplicate links
			of the study and UID-only links are kept once
		'''
		with self.assertRaises(ValueError):
			self.export(links=[self.link, self.series(SX_LINK, study_uid=OTHER_STUDY)])
		export = self.export(links=[SX_LINK, self.link, self.series(SX_LINK)])
		self.assertEqual(export.link_uids, [SX_PARENT, SX_LINK])

	def test_links_from_an_iterator(self):
		'''	Links given by a one-pass iterator are written, checked and deduplicated as a list is
		'''
		def uids(export):
			ds = dcmread(BytesIO(export.serialize().read()))
			return ([str(item.SeriesInstanceUID) for item in ds.SourceInstanceSequence],
				[str(item.SeriesInstanceUID) for item in ds.ReferencedSeriesSequence])
		listed, iterated = self.export(links=[self.link]), self.export(links=iter([self.link]))
		self.assertEqual(uids(iterated), uids(listed))
		self.assertEqual(uids(iterated), ([SX_PARENT, SX_LINK], [SX_PARENT, SX_LINK]))
		self.assertEqual(iterated.link_uids, [SX_PARENT, SX_LINK])
		with self.assertRaises(ValueError):
			self.export(links=iter([self.link]), series_uid=SX_LINK)
		with self.assertRaises(ValueError):
			self.export(links=iter([self.link, self.series(SX_LINK, study_uid=OTHER_STUDY)]))

	def test_upload_after_a_retry_returns_the_reply(self):
		'''	When `upload_image` retries after a refused attempt and the retry succeeds, `upload` returns that reply
		'''
		def reply(status):
			response = requests.models.Response()
			response.status_code, response._content = status, b'{}'
			return response
		replies = [reply(503), reply(200)]

		class Server:
			upload_image = OrthancServerBase.upload_image
			server_label = 'test'

			def orthanc_apiurl(self, path):
				return 'https://imaging.test/' + path

			def orthanc_request_headers(self, headers=None):
				return headers or {}

			def _request_post(self, url, onerror, **kwargs):
				reply = replies.pop(0)
				if not reply.ok:
					onerror(reply)
				return reply

		export = self.export()
		reply = export.upload(pacs=Server())
		self.assertIsNotNone(reply)
		self.assertTrue(reply.ok)
		self.assertEqual(replies, [])

	def test_links_frozen_at_construction(self):
		'''	A link resource the caller changes after the operation is built changes neither the identifiers nor
			the bytes of a retry after a lost reply
		'''
		op = self.export(links=iter([self.link, self.link]))
		self.pacs.store_then_fail = True
		with self.assertRaises(ClientOperationError):
			op.upload()
		self.pacs.store_then_fail = False
		self.link.series_uid = op.series_uid
		op.upload()
		self.assertEqual(self.pacs.payloads[0], self.pacs.payloads[1])
		for ds in self.pacs.files:
			self.assertEqual([str(item.SeriesInstanceUID) for item in ds.SourceInstanceSequence], [SX_PARENT, SX_LINK])
			self.assertEqual([str(item.SeriesInstanceUID) for item in ds.ReferencedSeriesSequence], [SX_PARENT, SX_LINK])
			self.assertEqual((str(ds.SeriesInstanceUID), str(ds.SOPInstanceUID)), (op.series_uid, op.content.sop_instance_uid))
		self.assertEqual(op.link_uids, [SX_PARENT, SX_LINK])
