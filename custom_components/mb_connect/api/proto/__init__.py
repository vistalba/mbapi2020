"""Message definitions of the Mercedes-Benz services, in a pool of their own.

Protobuf keeps all definitions of a process in one default pool and refuses a second,
different definition with the same name. Another integration for the same services has
definitions with the same names, so these modules register in a private pool.

The other files in this directory are generated. Do not edit them.
"""

from __future__ import annotations

from google.protobuf import any_pb2, descriptor_pb2, descriptor_pool, empty_pb2, struct_pb2, timestamp_pb2, wrappers_pb2

POOL = descriptor_pool.DescriptorPool()

for _module in (descriptor_pb2, wrappers_pb2, struct_pb2, timestamp_pb2, any_pb2, empty_pb2):
    POOL.AddSerializedFile(_module.DESCRIPTOR.serialized_pb)
