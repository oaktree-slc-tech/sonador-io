# Sonador IO Client
[Sonador IO](https://sonador.oak-tree.tech/io) is the data management interface of [Sonador](https://sonador.oak-tree.tech), which stores medical data so that it can be queried, retrieved and transferred.

The Sonador IO Client is the Python library for Sonador and its [Orthanc](https://code.oak-tree.tech/oak-tree/medical-imaging/orthanc-sonador) imaging servers. It provides models for imaging resources (patient, study, series, instance), Sonador's extension models (comments, worklists, tags), DICOM-SR annotations, and Medical 3D (M3D) models. Volume and spatial processing is in [Sonador 3D](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador3d).

Documentation: [Sonador IO Client](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/io/home) on the Sonador Platform wiki.


## Installation

```bash
pip install sonador --extra-index-url https://code.oak-tree.tech/api/v4/projects/335/packages/pypi/simple
```

The client needs the Oak-Tree fork of highdicom, which this index provides. Dependencies and installing from source: [Installation](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/io/home#installation).


## Usage
The [Sonador Examples](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-examples) repository has notebooks for connecting to a server, reading DICOM-SR documents and working with pixel data.

### DICOM-SR Annotations
Series Tags, measurements, arrows and landmark sets are written and read as DICOM-SR documents in the form the Sonador Viewer uses, so annotations pass between Python and the Viewer.

```python
from sonador.apisettings import Finding
from sonador.imaging.helpers.sr import SonadorImagingMeasurementReport

model = SonadorImagingMeasurementReport(sonador_ref_series=series,
    findings=[Finding.series_tag(tag)], report_procedure=procedure, record_instances=False)
document = model.create_sr()
```

Details: the [DICOM-SR notebook](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-examples/-/blob/master/sonador-client02.dicom-sr.ipynb) in Sonador Examples.

### M3D Models
`dcm_encode_m3d_models` encodes STL models with their units, frame of reference and source series. `dcm_m3d_frame` resolves the frame and units of a stored model.

```python
from sonador.imaging.helpers.m3d import dcm_m3d_frame

frame = dcm_m3d_frame(instance)
frame.units, frame.scale_to('m')
```

Details: [M3D Models in DICOM](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/io/m3d.models).

### A GLB Scene as a New M3D Series
`sonador.tasks.m3dglb` stores a glTF binary scene as a new M3D series derived from a parent series. Sonador IO for Blender uses it to export animated models.

```python
from sonador.tasks.m3dglb import M3DGlbExportContent, M3DGlbExportOperation

content = M3DGlbExportContent(glb, 'Motion')
operation = M3DGlbExportOperation(parent_series, content, 'Motion', 301, links=[ct_series])
response = operation.upload()       # raises on failure; call again to retry
```

Details: [A GLB Scene as a New M3D Series](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/io/m3d.glb-export).


## Development
Coding conventions and the test layout: [Development Patterns](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/io/dev.patterns).
