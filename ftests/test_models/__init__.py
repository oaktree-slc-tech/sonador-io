'''	Offline tests of the API model classes against stand-in responses (`sonador.test.fakes`): the
	imaging server and Orthanc group proxies (`models_servers`), worklist items and their parent studies
	(`models_worklists`), Series Tag `Meta` readback (`models_tags`), the server timestamps `ctime` /
	`mtime` of the Orthanc and extension models (`models_timestamps`), and the query strings sent to Orthanc
	(`models_queries`). No server connection is needed.

		python -m unittest sonador.ftests.test_models.models_servers sonador.ftests.test_models.models_worklists sonador.ftests.test_models.models_tags sonador.ftests.test_models.models_timestamps sonador.ftests.test_models.models_queries
'''
from .models_servers import *
from .models_worklists import *
from .models_tags import *
from .models_timestamps import *
from .models_queries import *
