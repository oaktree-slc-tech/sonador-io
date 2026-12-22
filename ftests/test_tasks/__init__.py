'''	Offline tests of the client tasks against stand-in responses (`sonador.test.fakes`): the download
	of imaging file archives (`tasks_images`). No server connection is needed.

		python -m unittest sonador.ftests.test_tasks.tasks_images
'''
from .tasks_images import *
