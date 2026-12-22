import os, logging, posixpath, shutil, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor

from ..apisettings import DCM_FILE_DICOMDIR
from ..imaging.orthanc.base import FILEARCHIVE_TYPE_DICOMDIR, FILEARCHIVE_TYPE_ZIPARCHIVE, FILEARCHIVE_CHUNK_SIZE, \
	ImagingDownloadCancelled

logger = logging.getLogger(__name__)


def download_imaging_filearchive(r, download_folder, extract=False, filearchive_type=FILEARCHIVE_TYPE_DICOMDIR,
		flat=False, progress=None, cancelled=None, estimate_size=False, verify=None,
		chunk_size=FILEARCHIVE_CHUNK_SIZE):
	'''	Download the file archive of an imaging resource and write it, or its contents, to disk. The
		archive is written to disk as it arrives and never held in memory. Makes one request (two
		with `estimate_size`).

		Each call writes the arriving archive to a temporary file of its own in `download_folder`
		(`<r.pk>.zip.<id>.part`), so calls for the same resource and folder may overlap. The file is
		removed when the call ends. An archive which cannot be read as a ZIP file, such as one cut
		short in transfer, raises `zipfile.BadZipFile` and replaces nothing.

		Layouts:
		* `extract=False`: the archive itself, `<download_folder>/<r.pk>.zip`
		* `extract=True`: the contents under their paths in the archive, `<download_folder>/<r.pk>/...`
		* `extract=True, flat=True`: the files of the archive directly in `download_folder`, under
		  the file names the archive gives them. The folders of the archive and the index of a
		  DICOMDIR archive are left out. No file is overwritten: a file whose name is taken, by an
		  earlier file of the archive or by a file already in the folder, gets a numbered name
		  (`IM0_2`). Names are compared without case. An archive of several series, or a second
		  archive for the same folder, is therefore better extracted with its folders.

		@input r (imaging resource model instance): patient, study or series to download
		@input download_folder (str): existing folder the data is written to
		@input extract (bool, default=False): write the contents of the archive rather than the archive
		@input filearchive_type (str, default=FILEARCHIVE_TYPE_DICOMDIR): `FILEARCHIVE_TYPE_ZIPARCHIVE`
			for the DICOM files as `.dcm`, `FILEARCHIVE_TYPE_DICOMDIR` for the DICOMDIR media layout
		@input flat (bool, default=False): with `extract`, write the files directly in `download_folder`
		@input progress (callable, default=None): called as `progress(received, expected)` while the
			archive arrives, with the bytes received and the expected size in bytes (None when unknown)
		@input cancelled (callable, default=None): polled while the archive arrives and between
			extracted files; a true result stops the download with `ImagingDownloadCancelled`. The
			partial archive is removed; files already extracted stay.
		@input estimate_size (bool, default=False): when the server announces no size for the archive,
			report the stored size of the resource (`r.statistics()`) as the expected size. The archive
			is compressed, so it is usually smaller than this estimate.
		@input verify (bool or str, default=None): TLS verification of the requests
		@input chunk_size (int, default=FILEARCHIVE_CHUNK_SIZE): bytes read from the server at a time

		@returns
		  - str: path of the archive (`extract=False`)
		  - list of str: paths of the extracted files (`extract=True`)
	'''
	if not os.path.exists(download_folder):
		raise ValueError('Download folder "%s" does not exist' % download_folder)
	if flat and not extract:
		raise ValueError('A flat layout applies to extracted archives: set extract=True')

	estimate = None
	if estimate_size and progress is not None:
		try:
			estimate = int(r.statistics(verify=verify).get('DiskSize') or 0) or None
		except Exception as err:
			logger.debug('No size estimate for the archive of %s: %s' % (r.pk, err))

	def report(received, expected):
		progress(received, expected or estimate)

	# The archive is written next to its destination, to a file only this call uses: a failed
	# download leaves nothing behind, and overlapping calls do not write into each other's data
	archive_path = os.path.join(download_folder, '%s.zip' % r.pk)
	partial_path = '%s.%s.part' % (archive_path, uuid.uuid4().hex)
	try:
		with open(partial_path, 'xb') as f:
			r.download_filearchive(f, filearchive_type=filearchive_type, verify=verify, chunk_size=chunk_size,
				progress=report if progress is not None else None, cancelled=cancelled)

		# Write data to file
		if not extract:
			# A transfer cut short ends without an error when the server announced no size. The
			# index of a ZIP file is at its end, so reading it shows that the archive is whole.
			with zipfile.ZipFile(partial_path, mode='r'):
				pass
			os.replace(partial_path, archive_path)
			logger.info('File archive for %s downloaded successfully to %s' % (r.pk, archive_path))
			return archive_path

		# Extract archive contents
		extract_folder = download_folder if flat else os.path.join(download_folder, r.pk)
		with zipfile.ZipFile(partial_path, mode='r') as a:
			extracted = _extract_filearchive(a, extract_folder, flat=flat, cancelled=cancelled, label=r.pk)

		logger.info('File archive for %s extacted to %s successfully' % (r.pk, extract_folder))
		return extracted

	finally:
		if os.path.exists(partial_path):
			os.remove(partial_path)


def _extract_filearchive(archive, extract_folder, flat=False, cancelled=None, label=''):
	'''	Write the files of an open archive to a folder: under their paths in the archive, or (`flat`)
		directly in the folder under their file names, without the DICOMDIR index. The flat layout
		overwrites nothing: a name taken in the folder or by an earlier file is numbered.

		@input archive (zipfile.ZipFile): open archive
		@input extract_folder (str): folder the files are written to (created when missing)
		@input flat (bool, default=False): drop the folders of the archive
		@input cancelled (callable, default=None): polled before each file; a true result raises
			`ImagingDownloadCancelled`
		@input label (str, default=''): resource named in the cancellation message

		@returns list of str: paths of the files written
	'''
	extracted, names = [], set()
	if flat:
		os.makedirs(extract_folder, exist_ok=True)
		names.update(name.lower() for name in os.listdir(extract_folder))

	for member in archive.infolist():
		if member.is_dir():
			continue
		if cancelled is not None and cancelled():
			raise ImagingDownloadCancelled('Extraction of the archive of %s was cancelled' % label)

		if not flat:
			extracted.append(archive.extract(member, extract_folder))
			continue

		name = posixpath.basename(member.filename)
		if name == DCM_FILE_DICOMDIR:
			continue

		# Files of different folders may share a name, and the folder may hold files already:
		# number the later ones. The file is created exclusively, so a file which appeared in the
		# folder after it was listed is not overwritten either.
		stem, ext = os.path.splitext(name)
		count = 1
		while True:
			if name.lower() not in names:
				fpath = os.path.join(extract_folder, name)
				try:
					f = open(fpath, 'xb')
					break
				except FileExistsError:
					pass
			count += 1
			name = '%s_%d%s' % (stem, count, ext)
		names.add(name.lower())

		try:
			with f, archive.open(member) as source:
				shutil.copyfileobj(source, f)
		except BaseException:
			os.remove(fpath)
			raise
		extracted.append(fpath)

	return extracted


def stream_imaging_series(sx, download_folder, tpool=None, threads=4):
	'''	Download the imaging data for the provided series and write contents to disk.
		Streaming downloads make one request for each file in the series.

		@input sx (sonador.imaging.orthanc.ImagingSeries): imaging series 
			to be downloaded
		@input download_folder (str): path to the download folder where the data should
			be stored
	'''
	if not os.path.exists(download_folder):
		raise ValueError('Download folder "%s" does not exist' % download_folder)

	# Create thread pool
	tpool = tpool or ThreadPoolExecutor(max_workers=threads)

	def _download_dcm(dcm):
		'''	Download the DCM instance and write to dest folder

			@returns True if download succesful
		'''
		dcm_fpath = os.path.join(download_folder, '%s.dcm' % dcm.pk)
		with open(dcm_fpath, 'wb') as f:
			dcm.dcmfile().save_as(f)

			logger.debug('DICOM file for series="%s" instance="%s" downloaded successfully: %s'
				% (sx.pk, dcm.pk, dcm_fpath))

			return True

	fcount = sum(tpool.map(_download_dcm, sx.instances_collection))
	logger.info('DICOM series="%s" downloaded successfully' % sx.pk)


def stream_imaging_study(s, download_folder, tpool=None, threads=4, **kwargs):
	'''	Download the imaging data for the provided study and write contents to disk.
		Streaming downloads make one request for each file in the study's DICOM's series.
		Series downloads delegate to `stream_imaging_series`.

		@input s (sonador.imaging.orthanc.ImagingStudy): imaging study to be downloaded
		@input download_folder (str): path to the download folder where the data should
			be stored
	'''
	if not os.path.exists(download_folder):
		raise ValueError('Download folder "%s" does not exist')

	# Create thread pool
	tpool = tpool or ThreadPoolExecutor(max_workers=threads)

	logger.info('<-- Begin streaming download of study="%s" -->')

	for sx in s.series_collection:

		# Create subfolder for imaging series (if it does not exist)
		sx_download_folder = os.path.join(download_folder, sx.pk)
		if not os.path.exists(sx_download_folder):
			os.mkdir(sx_download_folder)

		stream_imaging_series(sx, sx_download_folder, tpool=tpool, **kwargs)

	logger.info('<-- Streaming download of study="%s" finished successfully -->' % s.pk)


def stream_imaging_patient(p, download_folder, tpool=None, threads=4, **kwargs):
	'''	Download the imaging data for the provided patient and write contents to disk.
		Streaming downloads make one request per each file in each series associated with
		the patient. Study downloads delegate to `stream_imaging_study`.

		@input p (sonador.imiaging.orthanc.ImagingPatient): imaging patient to be downloaded
		@input download_folder (str): path to the download folder where the data
			should be stored
	'''
	if not os.path.exists(download_folder):
		raise ValueError('Download folder "%s" does not exist')

	# Create thread pool
	tpool = tpool or ThreadPoolExecutor(max_workers=threads)

	logger.info('<--## Begin streaming download of patient="%s" ##-->')

	for s in p.studies_collection:

		# Create subfolder for imaging study (if it does not exist)
		s_download_folder = os.path.join(download_folder, s.pk)
		if not os.path.exists(s_download_folder):
			os.mkdir(s_download_folder)

		stream_imaging_study(s, s_download_folder, tpool=tpool, **kwargs)

	logger.info('<--## Streaming download of patient="%s" finished successfully ##-->' % p.pk)
