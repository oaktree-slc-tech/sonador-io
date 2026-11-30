'''	Base classes of the SR data model: every object encodes itself with `create_sr` and exposes the result
	as `.sr`; members know the collection that holds them and collections serialize their members.
'''
import abc
from collections import OrderedDict
from typing import Sequence, Union

from client.utils.microservices import JsonObjectCollection
from client.utils.object import omit, pick
from highdicom.sr.templates import Code, CodedConcept


# SR Data Structures


class SRDataObject:
	'''	Structured reporting data object. Provides methods and properties for working with
		local data within Sonador.

		@type (str, default=None): string which describes the type of SR object.
			(Return value depends on the object type, and may not be defined.)
	'''
	def _init_srdata(self, object_type=None, codes:Sequence[Union[Code,CodedConcept]]=None):
		self._type = object_type
		self._codes = codes

	@property
	def type(self):
		return self._type

	@property
	def codes(self):
		return self._codes


class SRDataCollectionMember(SRDataObject):
	'''	Structured reporting data object which can be associated with a collection.
	'''
	def __init__(self, collection=None, 
			object_type=None, codes:Sequence[Union[Code,CodedConcept]]=None, **kwargs):
		self._init_srdata(object_type=object_type, codes=codes)
		self._init_collection(collection=collection)

	def _init_collection(self, collection=None):
		self.collection = collection

	@abc.abstractmethod
	def create_sr(self):
		'''	Encode a DICOM-SR representation of the collection
		'''	

	@property
	def sr(self):
		'''	SR encoded representation of the data object. Built on every access, so a model that was
			parsed and then edited re-emits its current state.

			@returns the result of `create_sr` (a highdicom content item, template or sequence, by class)
		'''
		return self.create_sr()


class SRDataObjectCollection(SRDataObject, JsonObjectCollection):
	'''	Collection of SR objects
	'''
	model = SRDataObject
	object_type_attr = 'object_type'

	def __init__(self, *args, object_type=None, codes:Sequence[Union[Code,CodedConcept]]=None, **kwargs):
		self._init_srdata(object_type=object_type, codes=codes)
		super().__init__(*args, **kwargs)

	def _init_collection_modelinstance(self, *args, **kwargs):
		'''	Initialize collection model instance
		'''
		return self.model(*args, **kwargs)

	def _init_collection_models(self, **kwargs):
		'''	Initialize collection models
		'''
		# Add object type and codes to model instance
		if not kwargs.get(self.object_type_attr) and self.type:
			kwargs[self.object_type_attr] = self.type
		if not kwargs.get('codes') and self.codes:
			kwargs['codes'] = self.codes

		# Add a reference to the collection
		if not kwargs.get('collection'):
			kwargs['collection'] = self

		def _init_model(data):
			'''	Initialize model instance from data
				1. If data is already a model, return instance
				2. If a dict (or structured dict), initialize data object
			'''
			if isinstance(data, self.model) \
				or (getattr(self, 'basemodel', None) and isinstance(data, getattr(self, 'basemodel', None))):
				return data

			# Tuple instance
			elif isinstance(data, (tuple, list)):
				return self._init_collection_modelinstance(*data, **kwargs)

			# Dictionary instance
			elif isinstance(data, (dict, OrderedDict)):

				# Determine if any keys need to be omitted.
				# Keys defined in the data dictionary should be used
				# over collection attributes.
				_okw = []
				if data.get('codes'): _okw.append('codes')

				# Ad collection keyword arguments to the data dict, omit any
				# keywords which are duplicated between collection and intance
				data.update(omit(pick(kwargs, kwargs.keys()), _okw))
				return self._init_collection_modelinstance(**data)

			raise NotImplementedError(
				'Unsupported data type "%s". Model data must be a dict or a model instance.' % type(data))

		return map(_init_model, self._objectdata)

	@abc.abstractmethod
	def create_sr(self):
		'''	Encode a DICOM-SR representation of the collection
		'''

	@property
	def sr(self):
		'''	SR encoded representation of the collection, built on every access.

			@returns the result of `create_sr` (a sequence or tuple of encoded members, by class)
		'''
		return self.create_sr()


DCMSR_TRANSFORM_TOLERANCE = 1e-6


def _code_key(code):
	'''	(value, designator, meaning) of a code, compared to detect an edited finding.

		@input code (Code or CodedConcept)
		@returns tuple
	'''
	return (getattr(code, 'value', None), getattr(code, 'scheme_designator', None), getattr(code, 'meaning', None))
