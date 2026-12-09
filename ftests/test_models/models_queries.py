'''	Tests of the query strings the Orthanc models send, offline. Orthanc reads `expand` as a Boolean
	and answers 400 to a value it does not recognize (`True`), so the client writes it as `true`.

	Run from the directory containing the `sonador` package:
		python -m unittest sonador.ftests.test_models.models_queries
'''
import unittest
from types import SimpleNamespace

from sonador.servers.base import OrthancServerBase
from sonador.imaging.orthanc.base import ImagingResourceCoreMixin, DcmInstanceCoreResource

from ...test.fakes import FakeResponse

__all__ = ['ExpandQueryTestCase']


class RecordingPacs:
	'''	Stand-in for an imaging server: builds URLs as the server classes do and records each GET
	'''
	scheme, netloc, server_label = 'https', 'pacs.invalid', 'fake'
	orthanc_apiurl = OrthancServerBase.orthanc_apiurl
	fetch_jobs = OrthancServerBase.fetch_jobs

	def __init__(self):
		self.urls = []
		self.server = SimpleNamespace(_init_dataclass=lambda cls, r, **kwargs: r)

	def orthanc_request_headers(self, headers=None, **kwargs):
		return dict(headers or {})

	def _request_get(self, url, *args, **kwargs):
		self.urls.append(url)
		return FakeResponse({}, url=url)


class ExpandQueryTestCase(unittest.TestCase):
	'''	`expand` is written in the form Orthanc accepts
	'''
	def setUp(self):
		self.pacs = RecordingPacs()
		self.resource = SimpleNamespace(pacs=self.pacs, pk='i1', resource_url='/instances/i1')

	def test_jobs_are_expanded_by_default(self):
		self.pacs.fetch_jobs()
		self.assertEqual(self.pacs.urls, ['https://pacs.invalid/jobs?expand=true'])

	def test_jobs_without_expansion_send_no_argument(self):
		self.pacs.fetch_jobs(expand=False)
		self.assertEqual(self.pacs.urls, ['https://pacs.invalid/jobs'])

	def test_attachment_info(self):
		ImagingResourceCoreMixin.attachment_info(self.resource, 'dicom')
		self.assertEqual(self.pacs.urls, ['https://pacs.invalid/instances/i1/attachments/dicom/info?expand=true'])

	def test_instance_tags(self):
		DcmInstanceCoreResource.fetch_tags(self.resource)
		DcmInstanceCoreResource.fetch_dcmtags(self.resource)
		self.assertEqual(self.pacs.urls, [
			'https://pacs.invalid/instances/i1/simplified-tags?expand=true',
			'https://pacs.invalid/instances/i1/tags?expand=true'])
