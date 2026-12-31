"""Message value (bytes) -> {field: Python value}, using the schema the message was written with.

Schema Registry's format: a zero byte, the 4-byte schema id, then the data. Both formats load the
schema from the registry at run time, so a new topic needs no code and no rebuild.
"""

import base64
import struct
from datetime import date, timezone

from confluent_kafka.schema_registry.avro import AvroDeserializer
from confluent_kafka.serialization import MessageField, SerializationContext
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, timestamp_pb2
from google.protobuf.descriptor import FieldDescriptor
from google.type import date_pb2


def avro_decoder(registry, topic: str):
    deserialize = AvroDeserializer(registry)
    return lambda data: deserialize(data, SerializationContext(topic, MessageField.VALUE))


def protobuf_decoder(registry, topic: str):
    schemas = {}  # schema id -> its file descriptor

    def file_descriptor(schema_id: int):
        if schema_id not in schemas:
            schema = registry.get_schema(schema_id, fmt="serialized")
            if schema.schema_type != "PROTOBUF":
                raise ValueError(f"schema {schema_id} is {schema.schema_type}, not PROTOBUF")
            pool = descriptor_pool.DescriptorPool()  # one each: versions of a schema share their names
            for imported in (timestamp_pb2, date_pb2):  # the imports a contract can use
                pool.AddSerializedFile(imported.DESCRIPTOR.serialized_pb)
            file = descriptor_pb2.FileDescriptorProto.FromString(base64.b64decode(schema.schema_str))
            pool.AddSerializedFile(file.SerializeToString())
            schemas[schema_id] = pool.FindFileByName(file.name)
        return schemas[schema_id]

    def decode(data: bytes | None):
        if data is None:
            return None
        if len(data) < 6 or data[0] != 0:
            raise ValueError("not in Schema Registry's format")
        file = file_descriptor(struct.unpack(">I", data[1:5])[0])
        path, start = _message_path(data, 5)
        descriptor = list(file.message_types_by_name.values())[path[0]]
        for index in path[1:]:
            descriptor = descriptor.nested_types[index]
        message = message_factory.GetMessageClass(descriptor)()
        message.ParseFromString(data[start:])
        return {f.name: _field(message, f) for f in descriptor.fields}

    return decode


def _message_path(data: bytes, pos: int) -> tuple[list[int], int]:
    """Which message of the schema this is: a count, then that many indexes. A count of 0 means [0]"""
    def varint(pos):
        result = shift = 0
        while True:
            byte = data[pos]
            result |= (byte & 0x7F) << shift
            pos, shift = pos + 1, shift + 7
            if not byte & 0x80:
                return (result >> 1) ^ -(result & 1), pos  # zigzag

    count, pos = varint(pos)
    path = []
    for _ in range(count):
        index, pos = varint(pos)
        path.append(index)
    return path or [0], pos


def _field(message, field: FieldDescriptor):
    value = getattr(message, field.name)
    if field.message_type and field.message_type.GetOptions().map_entry:
        return value  # maps aren't supported: convert.py refuses it if the contract lists the column
    if isinstance(field.default_value, list):  # repeated
        return [_plain(v) for v in value]
    if field.has_presence and not message.HasField(field.name):
        return None
    return _plain(value)


def _plain(value):
    name = getattr(getattr(value, "DESCRIPTOR", None), "full_name", None)
    if name == "google.type.Date":
        return date(value.year, value.month, value.day)
    if name == "google.protobuf.Timestamp":
        return value.ToDatetime(tzinfo=timezone.utc)
    return value


DECODERS = {"avro": avro_decoder, "protobuf": protobuf_decoder}
